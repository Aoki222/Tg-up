//go:build !(linux && (amd64 || arm64))

package uploader

import "os"

func dropFileCache(_ *os.File, _, _ int64) {}
