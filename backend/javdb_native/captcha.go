package main

import (
	"bytes"
	"context"
	"encoding/base64"
	"time"

	"github.com/FlanChanXwO/javdb-cli/sdk"
)

const authHost = "https://javdb.com"

func submitAuth(ctx context.Context, client *javdb.Client, req request) response {
	if req.Operation == "login" {
		if req.Username == "" || req.Password == "" || req.Captcha == "" || req.CaptchaKey == "" {
			return response{"status": "invalid_request"}
		}
		token, err := client.LoginWithCaptcha(ctx, req.Username, req.Password, req.CaptchaKey, req.Captcha)
		if err != nil {
			return loginFailure(err)
		}
		return response{"status": "ok", "host": authHost, "token": token}
	}

	challenge, err := client.FetchCaptcha(ctx)
	if err != nil {
		return loginFailure(err)
	}
	image := challenge.Image
	seconds := int(challenge.ExpiresIn / time.Second)
	if len(image) > 256<<10 || !bytes.HasPrefix(image, []byte("GIF8")) || seconds <= 0 {
		return response{"status": "captcha_unavailable"}
	}
	return response{
		"status": "ok", "captcha_key": challenge.Key,
		"image": base64.StdEncoding.EncodeToString(image), "expires_in": seconds,
	}
}
