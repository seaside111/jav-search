package main

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"sync/atomic"
	"testing"

	"github.com/FlanChanXwO/javdb-cli/sdk"
	"github.com/FlanChanXwO/javdb-cli/sdk/apierror"
)

func TestUpgradeRequired(t *testing.T) {
	for _, err := range []error{
		&apierror.Error{Action: "UpgradeRequired", Message: "private"},
		&apierror.AuthRequired{API: apierror.Error{Action: "UpgradeRequired"}},
		errors.New("route selection failed: https://a.test: timeout; https://b.test: UpgradeRequired: private"),
	} {
		if result := failed(err); result["status"] != "upgrade_required" || len(result) != 1 {
			t.Fatalf("expected sanitized upgrade status, got %v", result)
		}
	}
	if requiresUpgrade(errors.New("route selection failed: https://a.test: timeout")) ||
		requiresUpgrade(&apierror.Error{Action: "Rejected", Message: "UpgradeRequired"}) {
		t.Fatal("unrelated failure reported as upgrade")
	}
	if failed(&apierror.AuthRequired{API: apierror.Error{Action: "TokenExpired"}})["status"] != "auth_required" {
		t.Fatal("lost expired session status")
	}
}

func TestAccessRestriction(t *testing.T) {
	for _, err := range []error{
		errors.New("http 429\ndecode: response"),
		&apierror.Error{Action: "RateLimited"},
		&apierror.AuthRequired{API: apierror.Error{Message: "获取信息超过常规浏览，账号被暂停"}},
	} {
		if res := failed(err); res["status"] != "access_restricted" || len(res) != 1 {
			t.Fatal("expected sanitized restriction")
		}
	}
}

func TestLoginFailure(t *testing.T) {
	for _, test := range []struct {
		input  error
		status string
	}{
		{&apierror.Error{Action: "Rejected", Message: "private upstream response"}, "login_rejected"},
		{&apierror.Error{Action: "UpgradeRequired"}, "upgrade_required"},
		{&apierror.Error{Action: "InvalidCaptcha"}, "captcha_invalid"},
		{&apierror.Error{Action: "DeviceExpired"}, "captcha_expired"},
		{errDeviceStore, "device_store_failed"},
		{errors.New("http 403\ndecode: upstream HTML"), "access_restricted"},
		{context.DeadlineExceeded, "login_timeout"},
		{errors.New("http 403: private upstream response"), "access_restricted"},
		{errors.New("TLS connection failed"), "login_transport_error"},
	} {
		result := loginFailure(test.input)
		if result["status"] != test.status || result["message"] != nil {
			t.Fatalf("got %v, expected sanitized %s", result, test.status)
		}
	}
}

func TestDeviceAndCaptchaLogin(t *testing.T) {
	var registrations, submissions atomic.Int32
	const password = " 密碼+&=%#?! "
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || r.Header.Get("Authorization") != "" {
			t.Error("unexpected auth request")
		}
		if r.URL.Path == "/api/v2/devices" {
			registrations.Add(1)
			io.WriteString(w, `{"success":1,"data":{"device_id":"registered","device_secret":"private"}}`)
			return
		}
		if r.Header.Get("X-JD-Device") != "registered" || r.Header.Get("X-JD-Sign") == "" ||
			r.PostFormValue("device_uuid") != "original-uuid" {
			t.Error("request did not use the registered device and original UUID")
		}
		switch r.URL.Path {
		case "/api/v1/auth/captcha":
			io.WriteString(w, `{"success":1,"data":{"captcha_type":"image","captcha_key":"key","image":"R0lGODlh","expires_in":300}}`)
		case "/api/v1/sessions":
			submissions.Add(1)
			if r.Header.Get("Content-Type") != "application/x-www-form-urlencoded" ||
				r.PostFormValue("username") != "user" || r.PostFormValue("password") != password ||
				r.PostFormValue("captcha_key") != "key" || r.PostFormValue("captcha") != "a+b" {
				t.Error("invalid login form")
			}
			io.WriteString(w, `{"success":true,"data":{"access_token":"test-token"}}`)
		default:
			http.NotFound(w, r)
		}
	}))
	defer server.Close()
	path := filepath.Join(t.TempDir(), "config", "device.json")
	// The two requests run in separate client instances in production.
	newClient := func() *javdb.Client {
		c, err := javdb.New(javdb.WithHost(server.URL), javdb.WithDeviceUUID("original-uuid"),
			javdb.WithDeviceStore(deviceStore(path)))
		if err != nil {
			t.Fatal(err)
		}
		return c
	}
	challenge := submitAuth(t.Context(), newClient(), request{Operation: "captcha"})
	if challenge["status"] != "ok" || challenge["expires_in"] != 300 || challenge["image"] != "R0lGODlh" {
		t.Fatalf("captcha status: %v", challenge["status"])
	}
	reply := submitAuth(t.Context(), newClient(), request{
		Operation: "login", Username: "user", Password: password, CaptchaKey: challenge["captcha_key"].(string), Captcha: "a+b",
	})
	if reply["status"] != "ok" || reply["token"] != "test-token" || registrations.Load() != 1 || submissions.Load() != 1 {
		t.Fatalf("login status: %v, registrations: %d, submissions: %d", reply["status"], registrations.Load(), submissions.Load())
	}
	info, err := os.Stat(path)
	if err != nil || (runtime.GOOS != "windows" && info.Mode().Perm() != 0600) {
		t.Fatal("missing or non-private device file")
	}
	data, err := os.ReadFile(path)
	var stored map[string]string
	if err != nil || json.Unmarshal(data, &stored) != nil || len(stored) != 2 ||
		stored["device_id"] != "registered" || stored["device_secret"] != "private" {
		t.Fatal("expected only SDK device credentials to be persisted")
	}
	if err := os.WriteFile(path, []byte("{"), 0600); err != nil {
		t.Fatal(err)
	}
	if submitAuth(t.Context(), newClient(), request{Operation: "captcha"})["status"] != "device_store_failed" {
		t.Fatal("corrupt device data should not be silently replaced")
	}
}

func TestBrowseOrderAndRequestCount(t *testing.T) {
	for _, zone := range []string{"fc2", "censored", "uncensored"} {
		for _, tc := range []struct{ input, want string }{
			{"", "update"}, {"update", "update"}, {"release", "release"}, {"unknown", "update"},
		} {
			t.Run(zone+"/"+tc.input, func(t *testing.T) {
				var calls atomic.Int32
				server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if r.URL.Path == "/api/v2/devices" {
						io.WriteString(w, `{"success":1,"data":{"device_id":"device","device_secret":"test"}}`)
						return
					}
					calls.Add(1)
					if r.URL.Path != "/api/v1/movies/tags" || r.FormValue("sort_by") != tc.want ||
						r.FormValue("order_by") != "desc" || r.FormValue("page") != "2" || r.FormValue("limit") != "20" {
						t.Errorf("unexpected list request: %s", r.URL)
					}
					io.WriteString(w, `{"success":1,"data":{"movies":[]}}`)
				}))
				defer server.Close()
				res := send(request{Host: server.URL, DevicePath: filepath.Join(t.TempDir(), "device.json"),
					Operation: "browse", DeviceID: "uuid", Token: "saved", Zone: zone, SortBy: tc.input,
					Page: 2, Limit: 20, TimeoutMS: 3000})
				if res["status"] != "ok" || calls.Load() != 1 {
					t.Fatalf("status %v, list requests %d", res["status"], calls.Load())
				}
			})
		}
	}
}

func TestCatalogCompatibility(t *testing.T) {
	var details, links atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/api/v2/devices" {
			io.WriteString(w, `{"success":1,"data":{"device_id":"device","device_secret":"test"}}`)
			return
		}
		if r.Header.Get("Authorization") != "Bearer saved" {
			t.Error("missing session")
		}
		switch r.URL.Path {
		case "/api/v1/movies/tags", "/api/v2/search":
			if r.FormValue("page") != "2" || r.FormValue("limit") != "40" {
				t.Error("lost pagination")
			}
			if r.URL.Path == "/api/v2/search" && (r.FormValue("q") != "A+B" || r.FormValue("movie_type") != "3") {
				t.Error("lost FC2 search parameters")
			}
			io.WriteString(w, `{"success":1,"data":{"movies":[{"id":"Example","movie_type":3}],"actors":[],"has_more":false,"total_pages":2}}`)
		case "/api/v4/movies/Example":
			details.Add(1)
			io.WriteString(w, `{"success":1,"data":{"movie":{"id":"Example","preview_video_url":"preview"}}}`)
		case "/api/v1/movies/Example/magnets":
			links.Add(1)
			io.WriteString(w, `{"success":1,"data":{"magnets":[{"hash":"example","size":12}]}}`)
		default:
			http.NotFound(w, r)
		}
	}))
	defer server.Close()
	req := request{Host: server.URL, DevicePath: filepath.Join(t.TempDir(), "device.json"), DeviceID: "uuid",
		Token: "saved", MovieID: "Example", Query: "A+B", Zone: "fc2", Page: 2, Limit: 40, TimeoutMS: 3000}
	for _, op := range []string{"browse", "search", "detail", "magnets"} {
		req.Operation = op
		res := send(req)
		raw, _ := json.Marshal(res)
		var fields struct {
			Movies  []map[string]any `json:"movies"`
			Movie   map[string]any   `json:"movie"`
			Magnets []map[string]any `json:"magnets"`
		}
		if res["status"] != "ok" || json.Unmarshal(raw, &fields) != nil {
			t.Fatalf("%s: %v", op, res["status"])
		}
		switch op {
		case "browse", "search":
			if op == "search" && (string(res["has_more"].(json.RawMessage)) != "false" ||
				string(res["total_pages"].(json.RawMessage)) != "2" || res["actors"] != nil) {
				t.Fatal("search pagination fields were lost or unrelated dimensions leaked")
			}
			if len(fields.Movies) != 1 || fields.Movies[0]["movie_type"] != float64(3) {
				t.Fatalf("%s dropped original fields", op)
			}
		case "detail":
			if fields.Movie["id"] != "Example" || fields.Movie["preview_video_url"] != "preview" ||
				details.Load() != 1 || links.Load() != 0 {
				t.Fatal("detail must return preview metadata without fetching magnets")
			}
		case "magnets":
			if len(fields.Magnets) != 1 || fields.Magnets[0]["hash"] != "example" ||
				details.Load() != 1 || links.Load() != 1 {
				t.Fatal("magnets must make just one separate request")
			}
		}
	}
}
