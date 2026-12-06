package extrawork

import (
	"context"
	"fmt"
	"strings"
	"testing"

	"github.com/shopspring/decimal"
)

type singleServiceCatalog struct{ catalogFake }

func (c singleServiceCatalog) AllowsQuantity(code string, q decimal.Decimal) bool {
	return validQuantity(q) && (code != "LABOR" || q.LessThanOrEqual(d("1")))
}

func TestExtraEstimateRejectsCumulativeQuantity(t *testing.T) {
	f := newFixture(t)
	f.order(1, "0", false)
	f.s.catalog = singleServiceCatalog{f.s.catalog.(catalogFake)}
	t.Run("construction", func(t *testing.T) {
		f.s.parser = parserFake(func(context.Context, string) (ParsedEstimate, error) {
			line := ParsedItem{Code: "LABOR", Quantity: d("1"), Confidence: 1}
			return ParsedEstimate{Items: []ParsedItem{line, line}}, nil
		})
		if draft, err := f.s.Propose(f.ctx, 1, f.act(masterID, "две строки услуги")); err == nil || draft.DraftID != 0 {
			t.Fatalf("accepted an over-limit estimate: %+v, %v", draft, err)
		}
	})
	t.Run("saved draft", func(t *testing.T) {
		f.s.parser = parserFake(func(context.Context, string) (ParsedEstimate, error) {
			return ParsedEstimate{Items: []ParsedItem{{Code: "LABOR", Quantity: d("1"), Confidence: 1}}}, nil
		})
		draft, err := f.s.Propose(f.ctx, 1, f.act(masterID, "одна услуга"))
		must(t, err)
		duplicate := f.store.data.lines[draft.DraftID][0]
		duplicate.ID++
		f.store.data.lines[draft.DraftID] = append(f.store.data.lines[draft.DraftID], duplicate)
		if status, err := f.s.Confirm(f.ctx, 1, draft.DraftID, f.act(masterID, "согласовать")); err == nil {
			t.Fatalf("confirmed an over-limit saved draft: %s", status)
		}
		if state := f.store.data.approvals[draft.DraftID].Details.text("state"); state != draftState {
			t.Fatal(state)
		}
	})
}

func TestExtraPartialQuantityAndConfirmation(t *testing.T) {
	for _, tc := range []struct {
		name, quantity string
		wantPreview    bool
	}{
		{"unsupported quantity", "1", false}, {"keep original and confirm", "4.5", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newFixture(t)
			f.order(1, "0", false)
			router, telegram := newRouter(), &telegramFake{}
			Register(router, f.s, telegram, nil)
			var session Session
			draft := f.propose(1, "voice", awaiting)
			offer := f.deliver(telegram, fmt.Sprintf("1:extra_work:offer:%d.1:0", draft))
			lines := f.store.data.lines[draft]
			coolant := lines[1]
			f.s.llm = responseLLM(fmt.Sprintf(`{"label":"partial","confidence":0.99,"selection":[{"line_id":%d,"quantity":%s}]}`, coolant.ID, tc.quantity))
			msg := Message{Actor: clientTG, ChatID: clientTG, ID: 200, ReplyTo: offer.id, Text: "Оставьте только антифриз"}
			handled, err := router.message(f.ctx, msg, &session)
			must(t, err)
			if !handled {
				t.Fatal("offer reply not handled")
			}
			if state := f.store.data.approvals[draft].Details.text("state"); state != awaiting {
				t.Fatalf("reply changed offer before confirmation: %s", state)
			}
			must(t, f.s.CheckReply(f.ctx, OfferRef{1, draft, 1}, clientTG))
			var preview string
			for key, n := range f.store.data.notices {
				if strings.Contains(key, ":subset:") && n.Recipient == clientTG {
					preview = key
				}
			}
			if (preview != "") != tc.wantPreview {
				t.Fatalf("unexpected preview %q", preview)
			}
			if !tc.wantPreview {
				must(t, router.press(f.ctx, offer, 0, 0, &session))
				if state := f.store.data.approvals[draft].Details.text("state"); state != approved {
					t.Fatal(state)
				}
				return
			}
			notice := f.deliver(telegram, preview)
			if !strings.Contains(notice.text, "4,5 л") || !strings.Contains(notice.text, "3 150 ₽") {
				t.Fatal(notice.text)
			}
			if router.callbacks["x_subset"] == nil {
				t.Fatal("subset callback was not registered")
			}
			must(t, router.press(f.ctx, notice, 0, 0, &session))
			must(t, router.press(f.ctx, notice, 0, 0, &session))
			wantError(t, router.press(f.ctx, offer, 0, 0, &session), "обработан")
			if state := f.store.data.approvals[draft].Details.text("state"); state != revised {
				t.Fatal(state)
			}
			for id, a := range f.store.data.approvals {
				if a.Type == DraftType && a.Details.id("parent") == draft {
					rows := f.store.data.lines[id]
					if len(rows) != 1 || !rows[0].Quantity.Equal(d("4.5")) {
						t.Fatal(rows)
					}
					return
				}
			}
			t.Fatal("updated draft not found")
		})
	}
}

func TestExtraQuestionCannotBeClassifiedAsDecline(t *testing.T) {
	f := newFixture(t)
	f.order(1, "0", false)
	draft := f.propose(1, "voice", awaiting)
	f.s.llm = responseLLM(`{"label":"no","confidence":0.99,"selection":[]}`)
	ask := f.act(clientTG, "Почему так дорого?")
	result, err := f.s.Reply(f.ctx, OfferRef{1, draft, 1}, ask, "", 100)
	must(t, err)
	if result != question || f.store.data.approvals[draft].Details.text("state") != awaiting {
		t.Fatalf("question closed the offer: %q", result)
	}
	found := false
	for _, n := range f.store.data.notices {
		found = found || n.Recipient == masterID && strings.Contains(n.Data.text("text"), ask.Text)
	}
	if !found {
		t.Fatal("master did not receive the question")
	}
	result, err = f.s.Reply(f.ctx, OfferRef{1, draft, 1}, f.act(clientTG, "Нет, спасибо"), "", 100)
	must(t, err)
	if result != no || f.store.data.approvals[draft].Details.text("state") != declined {
		t.Fatal(result)
	}
}
