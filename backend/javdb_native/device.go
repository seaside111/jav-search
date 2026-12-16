package main

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"

	"github.com/FlanChanXwO/javdb-cli/sdk/device"
)

// Each command runs in a fresh process. Keep the SDK identity separate from the
// user's bearer session so signing also works before login and after logout.
type deviceStore string

var errDeviceStore = errors.New("device storage unavailable")

func (path deviceStore) Load(_ context.Context) (device.Credentials, error) {
	data, err := os.ReadFile(string(path))
	if errors.Is(err, os.ErrNotExist) {
		return device.Credentials{}, nil
	}
	var creds device.Credentials
	if err != nil || json.Unmarshal(data, &creds) != nil || creds.DeviceID == "" || creds.DeviceSecret == "" {
		return device.Credentials{}, errDeviceStore
	}
	return creds, nil
}

func (path deviceStore) Save(_ context.Context, creds device.Credentials) error {
	dir := filepath.Dir(string(path))
	if creds.DeviceID == "" || creds.DeviceSecret == "" || os.MkdirAll(dir, 0700) != nil {
		return errDeviceStore
	}
	file, err := os.CreateTemp(dir, ".javdb-app-device-*")
	if err != nil {
		return errDeviceStore
	}
	defer os.Remove(file.Name())
	err = json.NewEncoder(file).Encode(creds)
	if file.Close() != nil || err != nil || os.Rename(file.Name(), string(path)) != nil {
		return errDeviceStore
	}
	return nil
}
