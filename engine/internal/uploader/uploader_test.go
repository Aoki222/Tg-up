package uploader

import (
	"context"
	"os"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"

	"github.com/gotd/td/tgerr"

	"tgup-engine/internal/pacer"
)

type mockSender struct {
	mu           sync.Mutex
	sentParts    map[int]int64
	failPartOnce int
	floodOnce    bool
	alwaysFlood  int
	failPartErr  error
	calls        atomic.Int32
}

func (m *mockSender) SendBigPart(_ context.Context, fileID int64, part, _ int, _ []byte) error {
	m.calls.Add(1)
	m.mu.Lock()
	defer m.mu.Unlock()

	if m.alwaysFlood > 0 && part == 1 {
		return &tgerr.Error{Code: 420, Message: "FLOOD_WAIT_60", Type: "FLOOD_WAIT", Argument: 60}
	}
	if m.failPartOnce == part && !m.floodOnce {
		m.floodOnce = true
		return &tgerr.Error{Code: 420, Message: "FLOOD_WAIT_0", Type: "FLOOD_WAIT", Argument: 0}
	}
	if m.failPartErr != nil && part == 2 {
		return m.failPartErr
	}
	m.sentParts[part] = fileID
	return nil
}

func (m *mockSender) SendSmallPart(ctx context.Context, fileID int64, part int, data []byte) error {
	return m.SendBigPart(ctx, fileID, part, 1, data)
}

func TestUploadResumeSkipsCompletedPartsAndHandlesShortFlood(t *testing.T) {
	dir := t.TempDir()
	fp := filepath.Join(dir, "video.bin")
	// 11MB => > BigFileThreshold, 22 parts (last smaller)
	data := make([]byte, 11*1024*1024)
	if err := os.WriteFile(fp, data, 0o600); err != nil {
		t.Fatal(err)
	}

	s := &mockSender{
		sentParts:    make(map[int]int64),
		failPartOnce: 5,
	}
	reg := pacer.NewRegistry()
	var events []Event

	res := UploadFileWithSenders(
		context.Background(),
		Request{
			AccountKey: "bot_test",
			FilePath:   fp,
			FileID:     987654321,
			SkipParts:  []int{0, 1, 2},
			Workers:    2,
		},
		[]PartSender{s, s},
		reg,
		func(ev Event) { events = append(events, ev) },
	)

	if res.Type != "done" {
		t.Fatalf("expected done, got %+v", res)
	}
	if res.TotalParts != 22 {
		t.Fatalf("expected 22 parts, got %d", res.TotalParts)
	}
	// Skipped parts 0,1,2 must NOT be sent again
	for _, skipped := range []int{0, 1, 2} {
		if _, exists := s.sentParts[skipped]; exists {
			t.Fatalf("part %d should have been skipped", skipped)
		}
	}
	if len(s.sentParts) != 19 {
		t.Fatalf("expected 19 newly sent parts, got %d", len(s.sentParts))
	}
	if len(events) == 0 {
		t.Fatalf("expected progress events")
	}
}

func TestLongFloodReturnsDonePartsForResume(t *testing.T) {
	dir := t.TempDir()
	fp := filepath.Join(dir, "big.bin")
	data := make([]byte, 11*1024*1024)
	if err := os.WriteFile(fp, data, 0o600); err != nil {
		t.Fatal(err)
	}

	s := &mockSender{
		sentParts:   make(map[int]int64),
		alwaysFlood: 60,
	}
	reg := pacer.NewRegistry()

	res := UploadFileWithSenders(
		context.Background(),
		Request{
			AccountKey: "bot_flood",
			FilePath:   fp,
			FileID:     112233,
			SkipParts:  []int{0},
			Workers:    1,
		},
		[]PartSender{s},
		reg,
		nil,
	)

	if res.Type != "flood_wait" || res.Seconds != 60 {
		t.Fatalf("expected flood_wait 60s, got %+v", res)
	}
	if len(res.DoneParts) == 0 || res.DoneParts[0] != 0 {
		t.Fatalf("expected preserved done_parts containing skipped part 0, got %v", res.DoneParts)
	}
}
