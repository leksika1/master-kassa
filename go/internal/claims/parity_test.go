package claims

import (
	"context"
	"errors"
	"sync/atomic"
	"testing"
	"time"
)

func TestClaimPersistsBeforeInvestigationAndSurvivesCancellation(t *testing.T) {
	f := setup(t)
	started := make(chan struct{})
	var calls atomic.Int32
	f.llm = llmFunc(func(ctx context.Context, _ []ChatMessage, _ []Tool) (Turn, error) {
		if calls.Add(1) == 1 {
			close(started)
			<-ctx.Done()
			return Turn{}, ctx.Err()
		}
		return Turn{}, errors.New("duplicate investigation")
	})
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	action := actorAction(clientID, 220, "После ремонта снова появилась течь.")
	done := make(chan error, 1)
	go func() { _, err := f.Submit(ctx, orderID, action); done <- err }()
	select {
	case <-started:
	case <-time.After(2 * time.Second):
		t.Fatal("investigation did not start")
	}
	var saved *Approval
	err := f.db.Transaction(t.Context(), func(tx Tx) error {
		var err error
		saved, err = tx.ClaimByMessage(tenant, clientID, action.EventKey)
		return err
	})
	cancel()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("investigation did not stop")
	}
	if err != nil || saved == nil || field[string](saved.Details, "state") != review || saved.Text != action.Text {
		t.Fatalf("another transaction could not read the review before the model answered: %+v, %v", saved, err)
	}
	id, err := f.Submit(t.Context(), orderID, action)
	if err != nil || id != saved.ID || calls.Load() != 1 {
		t.Fatalf("duplicate claim: id=%d, calls=%d, err=%v", id, calls.Load(), err)
	}
}
