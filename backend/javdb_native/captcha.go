package main

import (
	"bytes"
	"context"
	"crypto/md5"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"mime/multipart"
	"net/http"
	"net/url"
	"strings"
	"time"

	"github.com/FlanChanXwO/javdb-cli/sdk"
)

const authHost = "https://javdb.com"
const authAppVersion = "1.9.44"

// The v0.8.5 SDK does not expose the signer or the new interactive auth API.
// The existing SDK remains responsible for catalog and authenticated queries.
func authSignature(now time.Time) string {
	const prefix = "71cf27bb3c0bcdf207b64abecddc970098c7421ee7203b9cdae54478478a199e7d5a6e1a57691123c1a931c057842fb73ba3b3c83bcd69c17ccf174081e3d8aa"
	const suffix = "lpw6vgqzsp"
	ts := now.Unix()
	digest := md5.Sum([]byte(fmt.Sprintf("%d%s", ts, prefix)))
	return fmt.Sprintf("%d.%s.%x", ts, suffix, digest)
}

func submitAuth(ctx context.Context, req request) response {
	path := "/api/v1/auth/captcha"
	var body io.Reader
	var contentType string
	if req.Operation == "login" {
		if req.DeviceID == "" || req.Username == "" || req.Password == "" || req.Captcha == "" || req.CaptchaKey == "" {
			return response{"status": "invalid_request"}
		}
		path = "/api/v1/sessions"
		buf := &bytes.Buffer{}
		form := multipart.NewWriter(buf)
		for key, value := range map[string]string{
			"username": req.Username, "password": req.Password, "captcha": req.Captcha, "captcha_key": req.CaptchaKey,
			"device_uuid": req.DeviceID, "device_name": "Pixel", "device_model": "Pixel 6",
			"platform": "android", "system_version": "13", "app_channel": "official",
			"app_version": "official", "app_version_number": authAppVersion,
		} {
			if err := form.WriteField(key, value); err != nil {
				return loginFailure(err)
			}
		}
		if err := form.Close(); err != nil {
			return loginFailure(err)
		}
		body, contentType = buf, form.FormDataContentType()
	}

	transport := http.DefaultTransport.(*http.Transport).Clone()
	defer transport.CloseIdleConnections()
	if req.Proxy != "" {
		proxy, err := url.Parse(req.Proxy)
		if err != nil || proxy.Hostname() == "" {
			return response{"status": "login_transport_error"}
		}
		transport.Proxy = http.ProxyURL(proxy)
	}
	client := &http.Client{Transport: transport, CheckRedirect: func(*http.Request, []*http.Request) error {
		return http.ErrUseLastResponse
	}}
	httpReq, err := http.NewRequestWithContext(ctx, http.MethodPost, authHost+path, body)
	if err != nil {
		return loginFailure(err)
	}
	httpReq.Header.Set("jdsignature", authSignature(time.Now()))
	httpReq.Header.Set("user-agent", "Dart/3.14 (dart:io)")
	httpReq.Header.Set("accept-language", "zh-TW")
	if contentType != "" {
		httpReq.Header.Set("content-type", contentType)
	}
	upstream, err := client.Do(httpReq)
	if err != nil {
		return loginFailure(err)
	}
	defer upstream.Body.Close()
	if upstream.StatusCode < 200 || upstream.StatusCode >= 300 {
		return response{"status": "login_http_error", "http_status": upstream.StatusCode}
	}
	var reply struct {
		Success json.RawMessage `json:"success"`
		Action  string          `json:"action"`
		Data    struct {
			Key         string `json:"captcha_key"`
			Image       string `json:"image"`
			Expires     int    `json:"expires_in"`
			Token       string `json:"token"`
			AccessToken string `json:"access_token"`
		} `json:"data"`
	}
	if err := json.NewDecoder(io.LimitReader(upstream.Body, 1<<20)).Decode(&reply); err != nil {
		return loginFailure(err)
	}
	switch string(reply.Success) {
	case "1", "true", `"1"`:
	default:
		return loginFailure(&javdb.APIError{Action: reply.Action})
	}
	if req.Operation == "login" {
		token := reply.Data.Token
		if token == "" {
			token = reply.Data.AccessToken
		}
		if token == "" {
			return response{"status": "login_transport_error"}
		}
		return response{"status": "ok", "host": authHost, "token": token}
	}
	image := strings.TrimPrefix(reply.Data.Image, "data:image/gif;base64,")
	decoded, err := base64.StdEncoding.DecodeString(image)
	if err != nil || len(decoded) > 256<<10 || !bytes.HasPrefix(decoded, []byte("GIF8")) || reply.Data.Key == "" || reply.Data.Expires <= 0 {
		return response{"status": "captcha_unavailable"}
	}
	return response{"status": "ok", "captcha_key": reply.Data.Key, "image": base64.StdEncoding.EncodeToString(decoded), "expires_in": reply.Data.Expires}
}
