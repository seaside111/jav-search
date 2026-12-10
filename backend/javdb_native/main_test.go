package main

import (
	"context"
	"errors"
	"testing"

	"github.com/FlanChanXwO/javdb-cli/sdk"
)

func TestLoginFailure(t *testing.T) {
	for _, test := range []struct {
		input  error
		status string
	}{
		{&javdb.APIError{Action: "Rejected", Message: "private upstream response"}, "login_rejected"},
		{&javdb.APIError{Action: "UpgradeRequired"}, "upgrade_required"},
		{&javdb.APIError{Action: "InvalidCaptcha"}, "captcha_invalid"},
		{context.DeadlineExceeded, "login_timeout"},
		{errors.New("http 403: private upstream response"), "login_http_error"},
		{errors.New("TLS connection failed"), "login_transport_error"},
	} {
		result := loginFailure(test.input)
		if result["status"] != test.status || result["message"] != nil {
			t.Fatalf("got %v, expected sanitized %s", result, test.status)
		}
	}
}
