package pacer

import (
	"context"
	"sync"
	"time"
)

const (
	DefaultDepth             = 3
	FloodBackoffBuffer       = 500 * time.Millisecond
	FloodAdjustDebounce      = 3 * time.Second
	InitialSafePartInterval  = 32 * time.Millisecond
	MaxPartInterval          = 250 * time.Millisecond
	MinPartIntervalClear     = 15 * time.Millisecond
)

// Config tunes per-account AIMD pacing thresholds.
type Config struct {
	InitialPartInterval  time.Duration
	MinPartIntervalClear time.Duration
	MaxPartInterval      time.Duration
}

// AccountPacer implements per-account AIMD pacing and a shared FloodWait backoff barrier.
type AccountPacer struct {
	mu               sync.Mutex
	depth            int
	partInterval     time.Duration
	initialInterval  time.Duration
	minClearInterval time.Duration
	maxInterval      time.Duration
	floodUntil       time.Time
	nextSendAt       time.Time
	lastAdjustAt     time.Time
}

func NewAccountPacer() *AccountPacer {
	return &AccountPacer{
		depth:            DefaultDepth,
		initialInterval:  InitialSafePartInterval,
		minClearInterval: MinPartIntervalClear,
		maxInterval:      MaxPartInterval,
	}
}

// Configure updates pacing bounds dynamically from per-request tuning.
func (p *AccountPacer) Configure(cfg Config) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if cfg.InitialPartInterval >= 0 {
		p.initialInterval = cfg.InitialPartInterval
	}
	if cfg.MinPartIntervalClear >= 0 {
		p.minClearInterval = cfg.MinPartIntervalClear
	}
	if cfg.MaxPartInterval > 0 {
		p.maxInterval = cfg.MaxPartInterval
	}
}

func (p *AccountPacer) CurrentDepth() int {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.depth < 1 {
		return 1
	}
	if p.depth > DefaultDepth {
		return DefaultDepth
	}
	return p.depth
}

func (p *AccountPacer) CurrentInterval() time.Duration {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.partInterval
}

// OnShortFlood advances the shared backoff barrier and applies debounced multiplicative decrease.
func (p *AccountPacer) OnShortFlood(wait time.Duration) (actualWait time.Duration, depth int, interval time.Duration) {
	p.mu.Lock()
	defer p.mu.Unlock()

	now := time.Now()
	if wait < 0 {
		wait = 0
	}
	target := now.Add(wait + FloodBackoffBuffer)
	if target.After(p.floodUntil) {
		p.floodUntil = target
	}
	if p.floodUntil.After(p.nextSendAt) {
		p.nextSendAt = p.floodUntil
	}

	if p.lastAdjustAt.IsZero() || now.Sub(p.lastAdjustAt) >= FloodAdjustDebounce {
		p.lastAdjustAt = now
		if p.depth > 1 {
			p.depth--
		}
		if p.partInterval <= 0 {
			p.partInterval = p.initialInterval
		} else {
			next := time.Duration(float64(p.partInterval) * 1.25)
			maxI := p.maxInterval
			if maxI <= 0 {
				maxI = MaxPartInterval
			}
			if next > maxI {
				next = maxI
			}
			p.partInterval = next
		}
	}

	return time.Until(p.floodUntil), p.depth, p.partInterval
}

// OnFileSuccess applies gentle additive increase when a multi-part file finishes with zero floods.
func (p *AccountPacer) OnFileSuccess(totalParts int, hadFlood bool) {
	if hadFlood || totalParts < 10 {
		return
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.partInterval > 0 {
		next := time.Duration(float64(p.partInterval) * 0.90)
		if next < p.minClearInterval {
			p.partInterval = 0
		} else {
			p.partInterval = next
		}
	}
	if p.depth < DefaultDepth {
		p.depth++
	}
}

// AcquireSendSlot waits for any active FloodWait barrier and smooth send slot.
func (p *AccountPacer) AcquireSendSlot(ctx context.Context) error {
	for {
		p.mu.Lock()
		now := time.Now()
		if p.floodUntil.After(now) {
			wait := p.floodUntil.Sub(now)
			p.mu.Unlock()
			select {
			case <-ctx.Done():
				return ctx.Err()
			case <-time.After(wait):
				continue
			}
		}

		interval := p.partInterval
		if interval <= 0 {
			p.mu.Unlock()
			return nil
		}

		slot := now
		if p.nextSendAt.After(slot) {
			slot = p.nextSendAt
		}
		p.nextSendAt = slot.Add(interval)
		delay := slot.Sub(now)
		p.mu.Unlock()

		if delay > 0 {
			select {
			case <-ctx.Done():
				return ctx.Err()
			case <-time.After(delay):
			}
		}
		return nil
	}
}

// Registry stores pacers per account key.
type Registry struct {
	mu     sync.Mutex
	pacers map[string]*AccountPacer
}

func NewRegistry() *Registry {
	return &Registry{pacers: make(map[string]*AccountPacer)}
}

func (r *Registry) Get(accountKey string) *AccountPacer {
	if accountKey == "" {
		accountKey = "default"
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	p, ok := r.pacers[accountKey]
	if !ok {
		p = NewAccountPacer()
		r.pacers[accountKey] = p
	}
	return p
}
