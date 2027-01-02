package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"sync"
	"syscall"
	"time"

	"tgup-engine/internal/pacer"
	"tgup-engine/internal/uploader"
)

func main() {
	sockPath := flag.String("sock", "/tmp/tgup-engine.sock", "unix socket path")
	flag.Parse()

	_ = os.Remove(*sockPath)
	ln, err := net.Listen("unix", *sockPath)
	if err != nil {
		log.Fatalf("listen unix %s: %v", *sockPath, err)
	}
	if err := os.Chmod(*sockPath, 0600); err != nil {
		log.Printf("chmod 0600 %s failed: %v", *sockPath, err)
	}
	defer func() {
		_ = ln.Close()
		_ = os.Remove(*sockPath)
	}()

	pacers := pacer.NewRegistry()

	mux := http.NewServeMux()
	mux.HandleFunc("GET /health", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"ok":true}`))
	})

	mux.HandleFunc("POST /upload", func(w http.ResponseWriter, r *http.Request) {
		var req uploader.Request
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			http.Error(w, fmt.Sprintf("bad request: %v", err), http.StatusBadRequest)
			return
		}
		w.Header().Set("Content-Type", "application/x-ndjson")
		w.WriteHeader(http.StatusOK)

		flusher, _ := w.(http.Flusher)
		enc := json.NewEncoder(w)
		var emitMu sync.Mutex

		emit := func(ev uploader.Event) {
			emitMu.Lock()
			defer emitMu.Unlock()
			_ = enc.Encode(ev)
			if flusher != nil {
				flusher.Flush()
			}
		}

		res := uploader.RunGotdUpload(r.Context(), req, pacers, emit)
		emit(res)
	})

	srv := &http.Server{
		Handler:           mux,
		ReadHeaderTimeout: 10 * time.Second,
	}

	stop := make(chan os.Signal, 1)
	signal.Notify(stop, syscall.SIGINT, syscall.SIGTERM)
	go func() {
		<-stop
		shutCtx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		_ = srv.Shutdown(shutCtx)
	}()

	log.Printf("tgup-engine listening on unix://%s", *sockPath)
	if err := srv.Serve(ln); err != nil && err != http.ErrServerClosed {
		log.Fatalf("serve: %v", err)
	}
}
