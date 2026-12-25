package main

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/url"
	"os"
	"strconv"
	"strings"
	"time"

	"github.com/FlanChanXwO/javdb-cli/sdk"
	"github.com/FlanChanXwO/javdb-cli/sdk/apierror"
	api "github.com/FlanChanXwO/javdb-cli/sdk/javdb"
	"github.com/FlanChanXwO/javdb-cli/sdk/routing"
)

type request struct {
	Operation  string `json:"operation"`
	Username   string `json:"username"`
	Password   string `json:"password"`
	Captcha    string `json:"captcha"`
	CaptchaKey string `json:"captcha_key"`
	Token      string `json:"token"`
	Host       string `json:"host"`
	DeviceID   string `json:"device_id"`
	DevicePath string `json:"device_path"`
	Proxy      string `json:"proxy"`
	Zone       string `json:"zone"`
	SortBy     string `json:"sort_by"`
	Page       int    `json:"page"`
	Limit      int    `json:"limit"`
	Query      string `json:"query"`
	MovieID    string `json:"movie_id"`
	TimeoutMS  int    `json:"timeout_ms"`
}

type response map[string]any

func requiresUpgrade(err error) bool {
	var apiError *apierror.Error
	if errors.As(err, &apiError) {
		return strings.EqualFold(apiError.Action, "UpgradeRequired")
	}
	// SelectHost flattens the individual API errors into one string.
	message := err.Error()
	return strings.HasPrefix(message, "route selection failed: ") && strings.Contains(message, ": UpgradeRequired:")
}

// Browse and Search both retain the original movie objects in Data.
func movieList(data map[string]json.RawMessage) response {
	raw := data["movies"]
	if len(raw) == 0 || string(raw) == "null" {
		raw = json.RawMessage("[]")
	}
	return response{"status": "ok", "movies": raw}
}

// Fail closed on explicit denials. These are defensive indicators, not a
// claim about the service's exact suspension reason or quota.
func restricted(err error) bool {
	msg := strings.ToLower(err.Error())
	if strings.HasPrefix(msg, "http 403") || strings.HasPrefix(msg, "http 429") {
		return true
	}
	var apiErr *apierror.Error
	if !errors.As(err, &apiErr) {
		return false
	}
	compact := strings.NewReplacer(" ", "", "_", "", "-", "").Replace(msg)
	for _, term := range []string{"suspend", "ratelimit", "toomanyrequests", "banned", "forbidden",
		"accessdenied", "accountlocked", "normalbrowsing", "unusualactivity", "常规浏览", "常規瀏覽", "已暂停", "已暫停", "被暂停", "被暫停",
		"过于频繁", "過於頻繁", "已封禁", "已停權"} {
		if strings.Contains(compact, term) {
			return true
		}
	}
	return false
}

func failed(err error) response {
	if restricted(err) {
		return response{"status": "access_restricted"}
	}
	if errors.Is(err, errDeviceStore) {
		return response{"status": "device_store_failed"}
	}
	if requiresUpgrade(err) {
		return response{"status": "upgrade_required"}
	}
	var auth *apierror.AuthRequired
	if errors.As(err, &auth) || strings.HasPrefix(err.Error(), "http 401") {
		return response{"status": "auth_required"}
	}
	return response{"status": "request_failed"}
}

func loginFailure(err error) response {
	if restricted(err) {
		return response{"status": "access_restricted"}
	}
	if errors.Is(err, errDeviceStore) {
		return response{"status": "device_store_failed"}
	}
	var apiError *apierror.Error
	if requiresUpgrade(err) {
		return response{"status": "upgrade_required"}
	}
	if errors.As(err, &apiError) {
		action := strings.ToLower(apiError.Action)
		if action == "deviceexpired" {
			return response{"status": "captcha_expired"}
		}
		if strings.Contains(action, "captcha") {
			return response{"status": "captcha_invalid"}
		}
		return response{"status": "login_rejected"}
	}
	var networkError net.Error
	if errors.Is(err, context.DeadlineExceeded) || (errors.As(err, &networkError) && networkError.Timeout()) {
		return response{"status": "login_timeout"}
	}
	if suffix, ok := strings.CutPrefix(err.Error(), "http "); ok {
		code, _, _ := strings.Cut(suffix, ":")
		code, _, _ = strings.Cut(code, "\n")
		if status, err := strconv.Atoi(code); err == nil && status >= 400 && status <= 599 {
			return response{"status": "login_http_error", "http_status": status}
		}
	}
	return response{"status": "login_transport_error"}
}

func send(req request) response {
	timeout := time.Duration(req.TimeoutMS) * time.Millisecond
	if timeout <= 0 || timeout > 15*time.Second {
		return response{"status": "invalid_request"}
	}
	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()

	host := req.Host
	auth := req.Operation == "captcha" || req.Operation == "login"
	if req.DeviceID == "" || req.DevicePath == "" {
		return response{"status": "invalid_request"}
	}
	if auth {
		// Never accept a caller-supplied destination for passwords.
		host = authHost
	} else if req.Operation != "probe" && (host == "" || req.Token == "") {
		return response{"status": "auth_required"}
	}
	store := deviceStore(req.DevicePath)
	client, err := javdb.New(
		javdb.WithHost(host), javdb.WithToken(req.Token), javdb.WithDeviceUUID(req.DeviceID),
		javdb.WithDeviceStore(store), javdb.WithProxy(req.Proxy), javdb.WithTimeout(timeout),
	)
	if err != nil {
		if auth {
			return loginFailure(err)
		}
		return failed(err)
	}
	if auth {
		return submitAuth(ctx, client, req)
	}
	if req.Operation == "probe" {
		selected, err := client.SelectHost(ctx, routing.SelectOptions{
			PreferredHost: host, Proxy: req.Proxy, DeviceUUID: req.DeviceID,
			DeviceStore: store, Timeout: 5 * time.Second,
		})
		if err != nil {
			if strings.Contains(err.Error(), errDeviceStore.Error()) {
				return response{"status": "device_store_failed"}
			}
			if requiresUpgrade(err) {
				return response{"status": "upgrade_required"}
			}
			return response{"status": "route_unavailable"}
		}
		endpoint, err := url.Parse(selected.Host)
		if err != nil {
			return response{"status": "route_unavailable"}
		}
		return response{"status": "route_ok", "host": endpoint.Hostname(), "elapsed_ms": selected.Latency.Milliseconds()}
	}

	switch req.Operation {
	case "check":
		if err := client.CheckAuth(ctx); err != nil {
			return failed(err)
		}
		return response{"status": "ok"}
	case "browse":
		sortBy := "update"
		if req.SortBy == api.SortReleaseDate {
			sortBy = api.SortReleaseDate
		}
		result, err := client.Browse(ctx, api.BrowseQuery{
			Zone: req.Zone, Page: req.Page, Limit: req.Limit, Sort: sortBy, Order: api.OrderDescending,
		})
		if err != nil {
			return failed(err)
		}
		return movieList(result.Data)
	case "search":
		result, err := client.Search(ctx, api.SearchQuery{
			Keyword: req.Query, Dimension: api.DimensionMovie, Zone: req.Zone, Page: req.Page, Limit: req.Limit,
		})
		if err != nil {
			return failed(err)
		}
		out := movieList(result.Data)
		// Forward explicit pagination hints only, never unrelated search dimensions.
		for _, key := range []string{"has_more", "total_pages"} {
			if raw := result.Data[key]; len(raw) > 0 {
				out[key] = raw
			}
		}
		return out
	case "detail":
		movie, err := client.GetMovie(ctx, req.MovieID)
		if err != nil {
			return failed(err)
		}
		if movie.Fields == nil {
			return response{"status": "request_failed"}
		}
		return response{"status": "ok", "movie": movie.Fields}
	case "magnets":
		magnets, err := client.ListMovieMagnets(ctx, req.MovieID)
		if err != nil {
			return failed(err)
		}
		rows := make([]map[string]any, len(magnets))
		for i, magnet := range magnets {
			rows[i] = magnet.Fields
		}
		return response{"status": "ok", "magnets": rows}
	default:
		return response{"status": "invalid_request"}
	}
}

func main() {
	var req request
	reply := response{"status": "invalid_request"}
	if err := json.NewDecoder(io.LimitReader(os.Stdin, 32<<10)).Decode(&req); err == nil {
		reply = send(req)
	}
	_ = json.NewEncoder(os.Stdout).Encode(reply)
}
