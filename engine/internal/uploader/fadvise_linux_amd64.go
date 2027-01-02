//go:build linux && amd64

package uploader

import (
	"os"
	"syscall"
)

const posixFadvDontNeed = 4

func dropFileCache(f *os.File, offset, length int64) {
	if f == nil || length <= 0 {
		return
	}
	_, _, _ = syscall.Syscall6(
		syscall.SYS_FADVISE64,
		f.Fd(),
		uintptr(offset),
		uintptr(length),
		uintptr(posixFadvDontNeed),
		0,
		0,
	)
}
