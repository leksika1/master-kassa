package bot

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/leksika1/master-kassa/go/internal/config"
	"github.com/leksika1/master-kassa/go/internal/db"
	"github.com/leksika1/master-kassa/go/internal/llm"
	"github.com/leksika1/master-kassa/go/internal/ownerqa"
)

func TestHelpCombinesRolesAndUsesQRForUnboundUsers(t *testing.T) {
	combined := helpText(true, true, true)
	for _, command := range []string{"/new", "/orders", "/extra", "/owner", "/unpaid", "/digest", "/claim"} {
		if !strings.Contains(combined, command) {
			t.Errorf("help omitted %s: %q", command, combined)
		}
	}
	if guest := helpText(false, false, false); !strings.Contains(guest, "QR") || strings.Contains(guest, "/claim") {
		t.Fatalf("guest help: %q", guest)
	}
}

func TestCheckoutNoticesAndManualFallbackControls(t *testing.T) {
	text, markup, err := render(notification{Order: 42, Kind: "final_offer", Data: db.Object{
		"amount": "1600.00", "card": "saved", "last4": "4242", "diagnostics_paid": "1800.00", "extra_paid": "720.00",
	}}, false)
	if err != nil || text != "Заказ №42. К оплате за основной ремонт — 1 600 ₽.\nУже оплачено: диагностика — 1 800 ₽, допработы — 720 ₽.\nСписать с карты *4242?" {
		t.Fatalf("final offer = %q, %v", text, err)
	}
	rows := markup.(Keyboard).Rows
	if rows[0][0].Callback != "mk:card:42:saved" || rows[1][0].Callback != "mk:invoice:42:" {
		t.Fatalf("final controls: %+v", rows)
	}
	if btn := manualButton(42); btn.Text != "Ввести вручную" || btn.Callback != "mk:edit:42:" {
		t.Fatalf("manual estimate control: %+v", btn)
	}
	if pending := masterCheckoutHint("checkout_processing", "bot", "qr-token"); strings.Contains(pending, "qr-token") {
		t.Fatalf("processing checkout exposes a link: %q", pending)
	}
	if checkout := masterCheckoutHint("checkout", "bot", "qr-token"); !strings.Contains(checkout, "https://t.me/bot?start=qr-token") {
		t.Fatalf("pending checkout omitted order QR link: %q", checkout)
	}
}

type ownerReportStore struct{ ownerqa.Store }

func (ownerReportStore) Owners(context.Context, int64) ([]int64, error) { return []int64{303}, nil }
func (ownerReportStore) ProviderOrders(_ context.Context, _ int64, _ ownerqa.ProviderKind, id string) (map[string]int64, error) {
	return map[string]int64{id: 42}, nil
}
func (ownerReportStore) Audit(context.Context, ownerqa.AuditEvent) error { return nil }

type ownerReportProvider struct{ ownerqa.MCPReader }

const privateDescription = "Служебная пометка: Лидия Тестова"

func (ownerReportProvider) GetPayment(_ context.Context, id string, _ int64) (map[string]any, error) {
	return map[string]any{"id": id, "status": "succeeded", "description": privateDescription,
		"amount": map[string]any{"value": "1500.00", "currency": "RUB"}}, nil
}

func TestOwnerPaymentDescriptionNeverReachesLLMOrReply(t *testing.T) {
	var calls atomic.Int32
	observed := make(chan string, 1)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch calls.Add(1) {
		case 1:
			fmt.Fprint(w, `{"choices":[{"message":{"tool_calls":[{"id":"payment","type":"function","function":{"name":"get_payment","arguments":"{\"object_id\":\"p-diagnostic\"}"}}]}}]}`)
		case 2:
			raw, err := io.ReadAll(r.Body)
			if err != nil {
				t.Error(err)
			}
			observed <- string(raw)
			fmt.Fprint(w, `{"choices":[{"message":{"content":"{\"metrics\":[\"m1.summary\"]}"}}]}`)
		}
	}))
	t.Cleanup(server.Close)
	qa := ownerqa.New(ownerReportStore{}, 1, nil, ownerReportProvider{}, ownerChat{&llm.Client{HTTP: server.Client(), Base: server.URL, Model: "fixture"}}, nil, nil, nil)
	reply, err := qa.Answer(t.Context(), 303, "Платёж p-diagnostic")
	if err != nil {
		t.Fatal(err)
	}
	if calls.Load() != 2 {
		t.Fatalf("expected two requests, got %d", calls.Load())
	}
	actual := <-observed
	if strings.Contains(actual, privateDescription) || strings.Contains(reply, privateDescription) {
		t.Fatalf("provider description leaked into the LLM request or owner reply")
	}
	if !strings.Contains(actual, "1500.00") || !strings.Contains(actual, "succeeded") ||
		!strings.Contains(reply, "1500,00") || !strings.Contains(reply, "успешно") {
		t.Fatalf("missing amount or status in request or reply %q", reply)
	}
}

func TestDigestDistinguishesRefusedProxyFromLostResponse(t *testing.T) {
	refusing, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	proxy := "http://" + refusing.Addr().String()
	if err := refusing.Close(); err != nil {
		t.Fatal(err)
	}
	api := &API{HTTP: config.HTTPClient(proxy, time.Second), Base: "http://telegram.example.invalid", Token: "fixture"}
	var rejected *ownerqa.DigestRejected
	if err := (ownerMessenger{api}).SendMessage(t.Context(), 303, "Digest"); !errors.As(err, &rejected) {
		t.Fatalf("confirmed connection refusal must allow retry: %v", err)
	}

	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		conn, _, err := w.(http.Hijacker).Hijack()
		if err != nil {
			t.Error(err)
			return
		}
		_ = conn.Close()
	}))
	t.Cleanup(server.Close)
	api = &API{HTTP: server.Client(), Base: server.URL, Token: "fixture"}
	err = (ownerMessenger{api}).SendMessage(t.Context(), 303, "Digest")
	if err == nil || errors.As(err, &rejected) || calls.Load() != 1 {
		t.Fatalf("lost response must leave one ambiguous attempt: err=%v requests=%d", err, calls.Load())
	}
}

func TestClaimCardResumesAtPythonPartBoundary(t *testing.T) {
	data := db.Object{"claim_id": 7, "version": 1, "complaint": "Появился шум", "decision": "redo_without_refund", "state": "proposed",
		"owner_text": "Проверить работу", "warranty": db.Object{"category": "Работы", "days": 30, "conditions": strings.Repeat("аб", 1000)}}
	n := notification{Order: 42, Parts: 1, Kind: "claim_proposal", Data: data}
	d := Delivery{}
	parts, err := d.parts(n)
	if err != nil {
		t.Fatal(err)
	}
	if len(parts) != 2 || !strings.HasPrefix(parts[0].text, "Заказ №42. Претензия №7") || parts[0].markup != nil || parts[1].markup == nil {
		t.Fatalf("incorrect card prefix or controls on resumed delivery")
	}
	python := os.Getenv("GO_TEST_PYTHON")
	if python == "" {
		return
	}
	root, err := filepath.Abs("../../..")
	if err != nil {
		t.Fatal(err)
	}
	cmd := exec.CommandContext(t.Context(), python, "-c", `
import json, sys
from types import SimpleNamespace
from master_kassa.bot.notifications import render, _message_parts

event = SimpleNamespace(work_order_id=42, kind="claim_proposal", data=json.load(sys.stdin))
text, markup = render(event, False)
print(json.dumps([list(_message_parts(event, text)), markup.model_dump(exclude_none=True)]))
`)
	cmd.Dir, cmd.Env = root, append(os.Environ(), "PYTHONPATH="+filepath.Join(root, "src"), "PYTHONDONTWRITEBYTECODE=1", "PYTHONIOENCODING=utf-8")
	payload, err := json.Marshal(data)
	if err != nil {
		t.Fatal(err)
	}
	cmd.Stdin = bytes.NewReader(payload)
	raw, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("Python card renderer: %v\n%s", err, raw)
	}
	var expected []json.RawMessage
	if err = json.Unmarshal(raw, &expected); err != nil || len(expected) != 2 {
		t.Fatalf("invalid Python output: %s", raw)
	}
	var texts []string
	if err = json.Unmarshal(expected[0], &texts); err != nil || len(texts) != len(parts) {
		t.Fatalf("Python returned %d parts, Go returned %d: %v", len(texts), len(parts), err)
	}
	if parts[0].text != texts[0] || parts[n.Parts].text != texts[n.Parts] {
		t.Fatal("resuming the Python delivery in Go changes the card text")
	}
	markup, err := json.Marshal(parts[n.Parts].markup)
	if err != nil {
		t.Fatal(err)
	}
	var goButtons, pythonButtons any
	if json.Unmarshal(markup, &goButtons) != nil || json.Unmarshal(expected[1], &pythonButtons) != nil || !reflect.DeepEqual(goButtons, pythonButtons) {
		t.Fatalf("controls differ: Go=%s Python=%s", markup, expected[1])
	}
}
