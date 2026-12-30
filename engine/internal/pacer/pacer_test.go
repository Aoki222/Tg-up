package pacer

import (
	"context"
	"testing"
	"time"
)

func TestPacerDebounceAndAIMDRecovery(t *testing.T) {
	p := NewAccountPacer()
	if p.CurrentDepth() != DefaultDepth {
		t.Fatalf("expected initial depth %d, got %d", DefaultDepth, p.CurrentDepth())
	}
	if p.CurrentInterval() != 0 {
		t.Fatalf("expected initial interval 0, got %v", p.CurrentInterval())
	}

	// Burst of 3 short floods inside debounce window should only step down once.
	p.OnShortFlood(1 * time.Second)
	p.OnShortFlood(1 * time.Second)
	p.OnShortFlood(2 * time.Second)
	if p.CurrentDepth() != DefaultDepth-1 {
		t.Fatalf("expected depth %d, got %d", DefaultDepth-1, p.CurrentDepth())
	}
	if p.CurrentInterval() != InitialSafePartInterval {
		t.Fatalf("expected interval %v, got %v", InitialSafePartInterval, p.CurrentInterval())
	}

	// Small file (<10 parts) should not accelerate recovery.
	p.OnFileSuccess(2, false)
	if p.CurrentInterval() != InitialSafePartInterval {
		t.Fatalf("small file should not change interval")
	}

	// Larger clean file should recover depth and reduce interval by 10%.
	p.OnFileSuccess(20, false)
	if p.CurrentDepth() != DefaultDepth {
		t.Fatalf("expected recovered depth %d, got %d", DefaultDepth, p.CurrentDepth())
	}
	expected := time.Duration(float64(InitialSafePartInterval) * 0.90)
	if p.CurrentInterval() != expected {
		t.Fatalf("expected interval %v, got %v", expected, p.CurrentInterval())
	}
}

func TestAcquireSendSlotRespectsCancel(t *testing.T) {
	p := NewAccountPacer()
	p.OnShortFlood(5 * time.Second)

	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Millisecond)
	defer cancel()
	if err := p.AcquireSendSlot(ctx); err == nil {
		t.Fatalf("expected context cancellation error")
	}
}
