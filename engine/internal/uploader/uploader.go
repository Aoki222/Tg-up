package uploader

import (
	"context"
	"crypto/rand"
	"crypto/sha1"
	"encoding/base64"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"math"
	"os"
	"sort"
	"sync"
	"sync/atomic"
	"time"

	"github.com/gotd/td/session"
	"github.com/gotd/td/telegram"
	"github.com/gotd/td/telegram/dcs"
	"github.com/gotd/td/tg"
	"github.com/gotd/td/tgerr"

	"tgup-engine/internal/pacer"
)

const (
	ChunkSize               = 512 * 1024
	BigFileThreshold        = 10 * 1024 * 1024
	InlineFloodMaxSeconds   = 15.0
	InlineFloodMaxEvents    = 20
	PerPartTransientRetries = 3
	ProgressInterval        = 200 * time.Millisecond
)

var chunkPool = sync.Pool{
	New: func() any {
		buf := make([]byte, ChunkSize)
		return &buf
	},
}

// TuningConfig overrides default pacing & FloodWait thresholds per upload request.
type TuningConfig struct {
	GoBigFileThresholdMB    int `json:"go_big_file_threshold_mb,omitempty"`
	GoInitialPartIntervalMs int `json:"go_initial_part_interval_ms,omitempty"`
	GoMinPartIntervalMs     int `json:"go_min_part_interval_ms,omitempty"`
	GoMaxPartIntervalMs     int `json:"go_max_part_interval_ms,omitempty"`
	GoInlineFloodMaxSeconds int `json:"go_inline_flood_max_seconds,omitempty"`
	GoInlineFloodMaxEvents  int `json:"go_inline_flood_max_events,omitempty"`
}

// Request describes a single file upload job sent by Python.
type Request struct {
	APIID      int           `json:"api_id"`
	APIHash    string        `json:"api_hash"`
	AccountKey string        `json:"account_key"`
	DCID       int           `json:"dc_id"`
	DCIP       string        `json:"dc_ip"`
	DCPort     int           `json:"dc_port"`
	AuthKeyB64 string        `json:"auth_key_b64"`
	FilePath   string        `json:"file_path"`
	FileID     int64         `json:"file_id"`
	SkipParts  []int         `json:"skip_parts"`
	Workers    int           `json:"workers"`
	Tuning     *TuningConfig `json:"tuning,omitempty"`
}

// Event is streamed back to Python as NDJSON.
type Event struct {
	Type       string `json:"type"` // "progress" | "done" | "interrupted" | "flood_wait" | "error"
	Uploaded   int64  `json:"uploaded,omitempty"`
	Total      int64  `json:"total,omitempty"`
	FileID     int64  `json:"file_id,omitempty"`
	TotalParts int    `json:"total_parts,omitempty"`
	DoneParts  []int  `json:"done_parts,omitempty"`
	Seconds    int    `json:"seconds,omitempty"`
	Error      string `json:"error,omitempty"`
}

// PartSender abstracts a single MTProto part-upload RPC for testing and live runs.
type PartSender interface {
	SendBigPart(ctx context.Context, fileID int64, part, totalParts int, data []byte) error
	SendSmallPart(ctx context.Context, fileID int64, part int, data []byte) error
}

type gotdSender struct {
	api *tg.Client
}

func (g *gotdSender) SendBigPart(ctx context.Context, fileID int64, part, totalParts int, data []byte) error {
	ok, err := g.api.UploadSaveBigFilePart(ctx, &tg.UploadSaveBigFilePartRequest{
		FileID:         fileID,
		FilePart:       part,
		FileTotalParts: totalParts,
		Bytes:          data,
	})
	if err != nil {
		return err
	}
	if !ok {
		return fmt.Errorf("telegram rejected big file part %d/%d", part, totalParts)
	}
	return nil
}

func (g *gotdSender) SendSmallPart(ctx context.Context, fileID int64, part int, data []byte) error {
	ok, err := g.api.UploadSaveFilePart(ctx, &tg.UploadSaveFilePartRequest{
		FileID:   fileID,
		FilePart: part,
		Bytes:    data,
	})
	if err != nil {
		return err
	}
	if !ok {
		return fmt.Errorf("telegram rejected file part %d", part)
	}
	return nil
}

// FloodError is returned when a FloodWait exceeds inline retry thresholds.
type FloodError struct {
	Seconds int
	Err     error
}

func (e *FloodError) Error() string {
	return fmt.Sprintf("FLOOD_WAIT_%d: %v", e.Seconds, e.Err)
}

type partTask struct {
	index  int
	bufPtr *[]byte
	length int
}

// UploadFileWithSenders executes multi-goroutine preallocated-buffer upload over provided senders.
func UploadFileWithSenders(
	ctx context.Context,
	req Request,
	senders []PartSender,
	pacers *pacer.Registry,
	emit func(Event),
) Event {
	if len(senders) == 0 {
		return Event{Type: "error", Error: "no upload senders available"}
	}
	f, err := os.Open(req.FilePath)
	if err != nil {
		return Event{Type: "error", Error: fmt.Sprintf("open file: %v", err)}
	}
	defer f.Close()

	stat, err := f.Stat()
	if err != nil {
		return Event{Type: "error", Error: fmt.Sprintf("stat file: %v", err)}
	}
	fileSize := stat.Size()
	if req.FileID == 0 {
		var b [8]byte
		_, _ = rand.Read(b[:])
		req.FileID = int64(binary.LittleEndian.Uint64(b[:]) & 0x7fffffffffffffff)
		if req.FileID == 0 {
			req.FileID = 1
		}
	}
	totalParts := 1
	if fileSize > 0 {
		totalParts = int(math.Ceil(float64(fileSize) / float64(ChunkSize)))
	}
	bigThreshold := int64(BigFileThreshold)
	inlineMaxSec := InlineFloodMaxSeconds
	inlineMaxEvents := InlineFloodMaxEvents
	if req.Tuning != nil {
		if req.Tuning.GoBigFileThresholdMB >= 10 {
			bigThreshold = int64(req.Tuning.GoBigFileThresholdMB) * 1024 * 1024
		}
		if req.Tuning.GoInlineFloodMaxSeconds >= 0 {
			inlineMaxSec = float64(req.Tuning.GoInlineFloodMaxSeconds)
		}
		if req.Tuning.GoInlineFloodMaxEvents >= 1 {
			inlineMaxEvents = req.Tuning.GoInlineFloodMaxEvents
		}
	}
	isBig := fileSize > bigThreshold

	completed := make(map[int]struct{}, totalParts)
	var skipSet map[int]struct{}
	var initialUploaded int64
	if isBig && len(req.SkipParts) > 0 {
		skipSet = make(map[int]struct{}, len(req.SkipParts))
		for _, idx := range req.SkipParts {
			if idx >= 0 && idx < totalParts {
				skipSet[idx] = struct{}{}
				completed[idx] = struct{}{}
				partLen := int64(ChunkSize)
				if rem := fileSize - int64(idx)*int64(ChunkSize); rem < partLen {
					partLen = rem
				}
				if partLen > 0 {
					initialUploaded += partLen
				}
			}
		}
	}

	var uploadedBytes atomic.Int64
	uploadedBytes.Store(initialUploaded)

	var (
		mu              sync.Mutex
		fileFloodEvents int
		firstErr        error
		floodSeconds    int
		lastReportAt    time.Time
		lastReported    int64 = -1
	)

	maybeReport := func(force bool) {
		if emit == nil {
			return
		}
		cur := uploadedBytes.Load()
		mu.Lock()
		now := time.Now()
		if !force && (cur == lastReported || (!lastReportAt.IsZero() && now.Sub(lastReportAt) < ProgressInterval)) {
			mu.Unlock()
			return
		}
		lastReported = cur
		lastReportAt = now
		mu.Unlock()
		emit(Event{Type: "progress", Uploaded: cur, Total: fileSize})
	}

	if initialUploaded > 0 {
		maybeReport(true)
	}

	accPacer := pacers.Get(req.AccountKey)
	if req.Tuning != nil {
		accPacer.Configure(pacer.Config{
			InitialPartInterval:  time.Duration(req.Tuning.GoInitialPartIntervalMs) * time.Millisecond,
			MinPartIntervalClear: time.Duration(req.Tuning.GoMinPartIntervalMs) * time.Millisecond,
			MaxPartInterval:      time.Duration(req.Tuning.GoMaxPartIntervalMs) * time.Millisecond,
		})
	}
	depth := accPacer.CurrentDepth()
	totalWorkers := len(senders) * depth
	if totalWorkers < 1 {
		totalWorkers = 1
	}

	// Buffered read-ahead channel sized to keep all worker slots saturated without blocking on disk.
	chCap := totalWorkers * 2
	if chCap < 8 {
		chCap = 8
	}
	partCh := make(chan partTask, chCap)

	runCtx, cancel := context.WithCancel(ctx)
	defer cancel()

	// Producer: pre-reads 512KB chunks into preallocated sync.Pool buffers.
	var prodErr error
	var prodWG sync.WaitGroup
	prodWG.Add(1)
	go func() {
		defer prodWG.Done()
		defer close(partCh)
		for partIdx := 0; partIdx < totalParts; partIdx++ {
			if skipSet != nil {
				if _, ok := skipSet[partIdx]; ok {
					continue
				}
			}
			if runCtx.Err() != nil {
				return
			}
			bufPtr := chunkPool.Get().(*[]byte)
			buf := *bufPtr
			offset := int64(partIdx) * int64(ChunkSize)
			expected := ChunkSize
			if rem := fileSize - offset; rem < int64(expected) {
				expected = int(rem)
			}
			if expected < 0 {
				expected = 0
			}
			n := 0
			if expected > 0 {
				var rErr error
				n, rErr = io.ReadFull(io.NewSectionReader(f, offset, int64(expected)), buf[:expected])
				if rErr != nil {
					chunkPool.Put(bufPtr)
					prodErr = fmt.Errorf("read part %d (expected %d, got %d): %w", partIdx, expected, n, rErr)
					cancel()
					return
				}
				dropFileCache(f, offset, int64(n))
			}
			select {
			case partCh <- partTask{index: partIdx, bufPtr: bufPtr, length: n}:
			case <-runCtx.Done():
				chunkPool.Put(bufPtr)
				return
			}
		}
	}()

	recordFailure := func(err error) {
		mu.Lock()
		if firstErr == nil {
			firstErr = err
			var fe *FloodError
			if errors.As(err, &fe) {
				floodSeconds = fe.Seconds
			}
		}
		mu.Unlock()
		cancel()
	}

	var workersWG sync.WaitGroup
	for w := 0; w < totalWorkers; w++ {
		sender := senders[w%len(senders)]
		workersWG.Add(1)
		go func(s PartSender) {
			defer workersWG.Done()
			for task := range partCh {
				func() {
					defer chunkPool.Put(task.bufPtr)
					payload := (*task.bufPtr)[:task.length]

					transientAttempt := 0
					for {
						if err := accPacer.AcquireSendSlot(runCtx); err != nil {
							return
						}
						var sendErr error
						if isBig {
							sendErr = s.SendBigPart(runCtx, req.FileID, task.index, totalParts, payload)
						} else {
							sendErr = s.SendSmallPart(runCtx, req.FileID, task.index, payload)
						}
						if sendErr == nil {
							mu.Lock()
							completed[task.index] = struct{}{}
							mu.Unlock()
							uploadedBytes.Add(int64(task.length))
							maybeReport(false)
							return
						}

						if errors.Is(sendErr, context.Canceled) || runCtx.Err() != nil {
							return
						}

						if waitDur, isFlood := tgerr.AsFloodWait(sendErr); isFlood {
							waitSec := waitDur.Seconds()
							if waitSec <= inlineMaxSec {
								mu.Lock()
								fileFloodEvents++
								cnt := fileFloodEvents
								mu.Unlock()
								if cnt <= inlineMaxEvents {
									accPacer.OnShortFlood(waitDur)
									continue
								}
							}
							secs := int(math.Ceil(waitSec))
							if secs < 1 {
								secs = 1
							}
							recordFailure(&FloodError{Seconds: secs, Err: sendErr})
							return
						}

						transientAttempt++
						if transientAttempt <= PerPartTransientRetries {
							backoff := time.Duration(transientAttempt) * 750 * time.Millisecond
							select {
							case <-runCtx.Done():
								return
							case <-time.After(backoff):
								continue
							}
						}
						recordFailure(sendErr)
						return
					}
				}()
			}
		}(sender)
	}

	workersWG.Wait()
	prodWG.Wait()

	if prodErr != nil && firstErr == nil {
		firstErr = prodErr
	}

	if firstErr == nil && len(completed) == totalParts {
		accPacer.OnFileSuccess(totalParts, fileFloodEvents > 0)
		maybeReport(true)
		return Event{
			Type:       "done",
			FileID:     req.FileID,
			TotalParts: totalParts,
			Uploaded:   fileSize,
			Total:      fileSize,
		}
	}

	doneParts := make([]int, 0, len(completed))
	for p := range completed {
		doneParts = append(doneParts, p)
	}
	sort.Ints(doneParts)

	if floodSeconds > 0 {
		return Event{
			Type:       "flood_wait",
			FileID:     req.FileID,
			TotalParts: totalParts,
			DoneParts:  doneParts,
			Seconds:    floodSeconds,
			Error:      firstErr.Error(),
		}
	}
	errStr := "upload interrupted"
	if firstErr != nil {
		errStr = firstErr.Error()
	} else if ctx.Err() != nil {
		errStr = ctx.Err().Error()
	}
	return Event{
		Type:       "interrupted",
		FileID:     req.FileID,
		TotalParts: totalParts,
		DoneParts:  doneParts,
		Error:      errStr,
	}
}

// RunGotdUpload dials parallel gotd/td clients sharing the in-memory auth_key and executes upload.
func RunGotdUpload(ctx context.Context, req Request, pacers *pacer.Registry, emit func(Event)) Event {
	authKey, err := base64.StdEncoding.DecodeString(req.AuthKeyB64)
	if err != nil || len(authKey) != 256 {
		return Event{Type: "error", Error: fmt.Sprintf("invalid auth_key: len=%d err=%v", len(authKey), err)}
	}
	h := sha1.Sum(authKey)
	authKeyID := h[12:20]

	workers := req.Workers
	if workers < 1 {
		workers = 1
	}
	if workers > 8 {
		workers = 8
	}

	dcAddr := fmt.Sprintf("%s:%d", req.DCIP, req.DCPort)
	dcList := dcs.List{
		Options: []tg.DCOption{
			{
				ID:        req.DCID,
				IPAddress: req.DCIP,
				Port:      req.DCPort,
			},
		},
	}

	uploadCtx, cancelUpload := context.WithCancel(ctx)
	defer cancelUpload()

	senders := make([]PartSender, workers)
	clients := make([]*telegram.Client, workers)
	var readyWG sync.WaitGroup
	readyWG.Add(workers)

	var connMu sync.Mutex
	var connErr error

	for i := 0; i < workers; i++ {
		storage := new(session.StorageMemory)
		loader := session.Loader{Storage: storage}
		if err := loader.Save(uploadCtx, &session.Data{
			DC:        req.DCID,
			Addr:      dcAddr,
			AuthKey:   authKey,
			AuthKeyID: authKeyID,
		}); err != nil {
			return Event{Type: "error", Error: fmt.Sprintf("init memory session: %v", err)}
		}

		client := telegram.NewClient(req.APIID, req.APIHash, telegram.Options{
			DC:             req.DCID,
			DCList:         dcList,
			SessionStorage: storage,
			NoUpdates:      true,
		})
		clients[i] = client

		idx := i
		go func(c *telegram.Client) {
			var doneOnce sync.Once
			markReady := func() { doneOnce.Do(readyWG.Done) }
			defer markReady()
			err := c.Run(uploadCtx, func(runCtx context.Context) error {
				senders[idx] = &gotdSender{api: c.API()}
				markReady()
				<-runCtx.Done()
				return runCtx.Err()
			})
			if err != nil && !errors.Is(err, context.Canceled) {
				connMu.Lock()
				if connErr == nil {
					connErr = err
				}
				connMu.Unlock()
				cancelUpload()
			}
		}(client)
	}

	readyCh := make(chan struct{})
	go func() {
		readyWG.Wait()
		close(readyCh)
	}()

	select {
	case <-readyCh:
		connMu.Lock()
		cErr := connErr
		connMu.Unlock()
		if cErr != nil || uploadCtx.Err() != nil {
			errMsg := "connection aborted"
			if cErr != nil {
				errMsg = cErr.Error()
			}
			return Event{Type: "interrupted", FileID: req.FileID, Error: errMsg}
		}
		for _, s := range senders {
			if s == nil {
				return Event{Type: "interrupted", FileID: req.FileID, Error: "incomplete sender initialization"}
			}
		}
	case <-uploadCtx.Done():
		connMu.Lock()
		errMsg := "connection aborted"
		if connErr != nil {
			errMsg = connErr.Error()
		}
		connMu.Unlock()
		return Event{Type: "interrupted", FileID: req.FileID, Error: errMsg}
	case <-time.After(25 * time.Second):
		cancelUpload()
		return Event{Type: "interrupted", FileID: req.FileID, Error: "connect timeout"}
	}

	res := UploadFileWithSenders(uploadCtx, req, senders, pacers, emit)
	cancelUpload()
	return res
}
