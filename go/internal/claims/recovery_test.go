package claims

import (
	"context"
	"fmt"
	"sync"
	"testing"
	"time"
)

type tickRegistry map[string]func(context.Context) error

func (r tickRegistry) OnTick(name string, tick func(context.Context) error) { r[name] = tick }

func TestPollerRecoversInterruptedClaimExactlyOnce(t *testing.T) {
	f := setup(t)
	started := make(chan struct{})
	f.llm = llmFunc(func(ctx context.Context, _ []ChatMessage, _ []Tool) (Turn, error) {
		close(started)
		<-ctx.Done()
		return Turn{}, ctx.Err()
	})
	action := actorAction(clientID, 221, "После ремонта снова стучит.")
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	result := make(chan int64, 1)
	go func() { id, _ := f.Submit(ctx, orderID, action); result <- id }()
	select {
	case <-started:
	case <-time.After(2 * time.Second):
		t.Fatal("model was not reached")
	}
	cancel()
	var id int64
	select {
	case id = <-result:
	case <-time.After(2 * time.Second):
		t.Fatal("cancelled claim did not exit")
	}
	if id == 0 || len(f.db.approvals) != 1 || len(f.db.notices) != 0 {
		t.Fatal("expected only the persisted claim")
	}

	register := func(after time.Duration) func(context.Context) error {
		restarted := New(tenant, f.catalog, f.db, f.rules, f.provider, nil, fixedClock{f.at.Add(after)})
		registry := tickRegistry{}
		RegisterPoller(registry, restarted)
		if registry["claims"] == nil {
			t.Fatal("claim recovery missing from the poller")
		}
		return registry["claims"]
	}
	if err := register(investigationDeadline - time.Second)(t.Context()); err != nil {
		t.Fatal(err)
	}
	if len(f.db.notices) != 0 {
		t.Fatal("the poller recovered an investigation before its deadline")
	}
	tick := register(investigationDeadline + time.Second)
	var wg sync.WaitGroup
	results := make(chan error, 2)
	for range 2 {
		wg.Go(func() { results <- tick(t.Context()) })
	}
	wg.Wait()
	for range 2 {
		if err := <-results; err != nil {
			t.Fatal(err)
		}
	}
	if err := tick(t.Context()); err != nil {
		t.Fatal(err)
	}
	replay := New(tenant, f.catalog, f.db, f.rules, f.provider, nil, fixedClock{f.at.Add(2 * time.Minute)})
	replayID, err := replay.Submit(t.Context(), orderID, action)
	if err != nil || replayID != id || len(f.db.approvals) != 1 || len(f.db.notices) != 1 {
		t.Fatalf("wrong recovery: id=%d, replay=%d, cards=%d, err=%v", id, replayID, len(f.db.notices), err)
	}
	key := fmt.Sprintf("%d:claim_proposal:%d:1:%d", orderID, id, ownerID)
	notice, ok := f.db.notices[key]
	if !ok || field[string](notice.Data, "state") != review || notice.Recipient != ownerID {
		t.Fatalf("wrong review card: %+v", f.db.notices)
	}
	finished := 0
	for _, audit := range f.db.audits {
		if audit.Tool == "claim_investigation" {
			finished++
		}
	}
	if finished != 1 {
		t.Fatalf("claim finalized %d times", finished)
	}
}
