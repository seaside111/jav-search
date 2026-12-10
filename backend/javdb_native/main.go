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
	Proxy      string `json:"proxy"`
	Zone       string `json:"zone"`
	Page       int    `json:"page"`
	Limit      int    `json:"limit"`
	Query      string `json:"query"`
	MovieID    string `json:"movie_id"`
	TimeoutMS  int    `json:"timeout_ms"`
}

type response map[string]any

func listOrEmpty(rows []map[string]any) []map[string]any {
	if rows == nil {
		return []map[string]any{}
	}
	return rows
}

func failed(err error) response {
	var auth *javdb.AuthRequired
	if errors.As(err, &auth) {
		return response{"status": "auth_required"}
	}
	return response{"status": "request_failed"}
}

func loginFailure(err error) response {
	var auth *javdb.AuthRequired
	var apiError *javdb.APIError
	if errors.As(err, &auth) {
		apiError = &auth.API
	}
	if apiError != nil || errors.As(err, &apiError) {
		action := strings.ToLower(apiError.Action)
		if action == "upgraderequired" {
			return response{"status": "upgrade_required"}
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

	if req.Operation == "captcha" || req.Operation == "login" {
		return submitAuth(ctx, req)
	}
	host := req.Host
	if req.Operation == "probe" {
		if req.DeviceID == "" {
			return response{"status": "invalid_request"}
		}
		probeContext, finishProbe := context.WithTimeout(ctx, 6*time.Second)
		selected, err := javdb.SelectAutoHost(probeContext, javdb.AutoHostOptions{
			PreferredHost: host, Proxy: req.Proxy, DeviceUUID: req.DeviceID, Timeout: 3 * time.Second,
		})
		finishProbe()
		if err != nil {
			return response{"status": "route_unavailable"}
		}
		endpoint, err := url.Parse(selected.Host)
		if err != nil {
			return response{"status": "route_unavailable"}
		}
		return response{"status": "route_ok", "host": endpoint.Hostname(), "elapsed_ms": selected.Latency.Milliseconds()}
	}
	if host == "" || req.Token == "" || req.DeviceID == "" {
		return response{"status": "auth_required"}
	}
	client, err := javdb.New(
		javdb.WithHost(host), javdb.WithToken(req.Token), javdb.WithDeviceUUID(req.DeviceID),
		javdb.WithProxy(req.Proxy), javdb.WithTimeout(timeout),
	)
	if err != nil {
		return failed(err)
	}

	switch req.Operation {
	case "check":
		if err := client.CheckAuth(ctx); err != nil {
			return failed(err)
		}
		return response{"status": "ok"}
	case "browse":
		result, err := client.Browse(ctx, javdb.BrowseOptions{
			Zone: req.Zone, Page: req.Page, Limit: req.Limit, Sort: "update", Order: "desc",
		})
		if err != nil {
			return failed(err)
		}
		return response{"status": "ok", "movies": listOrEmpty(result.Movies())}
	case "search":
		result, err := client.Search(ctx, req.Query, javdb.SearchOptions{
			Type: "movie", Zone: req.Zone, Page: req.Page, Limit: req.Limit,
		})
		if err != nil {
			return failed(err)
		}
		return response{"status": "ok", "movies": listOrEmpty(result.Movies())}
	case "detail", "preview":
		movie, err := client.MovieDetail(ctx, req.MovieID)
		if err != nil {
			return failed(err)
		}
		if movie == nil {
			return response{"status": "request_failed"}
		}
		if req.Operation == "preview" {
			return response{"status": "ok", "url": movie["preview_video_url"]}
		}
		magnets, err := client.MovieMagnets(ctx, req.MovieID)
		if err != nil {
			return failed(err)
		}
		movie["magnets"] = listOrEmpty(magnets)
		return response{"status": "ok", "movie": movie}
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
