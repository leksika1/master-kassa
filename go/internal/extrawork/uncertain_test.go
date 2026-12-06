package extrawork

import (
	"fmt"
	"strings"
	"testing"
)

func TestReplyToUncertainOfferWithOrWithoutButton(t *testing.T) {
	for _, withButton := range []bool{true, false} {
		t.Run(fmt.Sprintf("button=%t", withButton), func(t *testing.T) {
			f := newFixture(t)
			f.order(1, "0", false)
			b := &Bot{service: f.s, messenger: &telegramFake{}}
			draft := f.propose(1, "coolant", awaiting)
			key := fmt.Sprintf("1:extra_work:offer:%d.1:0", draft)
			notice := f.store.data.notices[key]
			notice.Data["test_uncertain"] = true
			f.store.data.notices[key] = notice
			f.s.llm = responseLLM(`{"label":"question","confidence":0.99,"selection":[]}`)
			reply := Message{Actor: clientTG, ChatID: clientTG, ID: 71, ReplyTo: 70, Text: "Почему нужно менять антифриз?"}
			if withButton {
				reply.OfferButton = fmt.Sprintf("mk:x_reply:1:%d.1", draft)
			}
			handled, err := b.handleMessage(f.ctx, reply, &Session{})
			must(t, err)
			if !handled {
				t.Fatal("reply can fall through to claims")
			}
			found := false
			for _, n := range f.store.data.notices {
				found = found || n.Recipient == masterID && strings.Contains(n.Data.text("text"), reply.Text)
			}
			if found != withButton {
				t.Fatal("unverified or missing reply binding")
			}
			text := b.messenger.(*telegramFake).last().text
			if !withButton && !strings.Contains(text, "Написать ответ") {
				t.Fatal(text)
			}
			offers := 0
			for key := range f.store.data.notices {
				if strings.Contains(key, ":offer:") {
					offers++
				}
			}
			if offers != 1 {
				t.Fatal("uncertain offer reissued")
			}
		})
	}
}
