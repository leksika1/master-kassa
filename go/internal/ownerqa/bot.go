package ownerqa

import (
	"context"
	"errors"
	"github.com/leksika1/master-kassa/go/internal/llm"
	"maps"
	"slices"
	"strings"
	"time"
	"unicode/utf8"
)

const ownerOnly = "Команда доступна владельцу."
const questionsUnavailable = "Ответы на свободные вопросы не настроены. Доступны команды /digest и /unpaid."
const invalidQuestion = "Пришлите один вопрос текстом или коротким голосовым сообщением."
const voiceTooLong = "Пришлите запись до 4 минут или задайте вопрос текстом."

type FlowError string

func (e FlowError) Error() string { return string(e) }

type Service struct {
	analytics   analytics
	provider    provider
	chat        LLM
	messenger   Messenger
	transcriber VoiceTranscriber
	clock       Clock
}

type systemClock struct{}

func (systemClock) Now() time.Time { return time.Now().UTC() }

// New constructs a service for a single business. Categories maps codifier item codes
// to categories. A nil LLM keeps both commands enabled. A nil clock uses system time.
func New(store Store, businessID int64, categories map[string]string, reader MCPReader, llm LLM,
	messenger Messenger, transcriber VoiceTranscriber, clock Clock) *Service {
	if clock == nil {
		clock = systemClock{}
	}
	return &Service{
		analytics: analytics{store: store, businessID: businessID, categories: maps.Clone(categories)},
		provider:  provider{store: store, businessID: businessID, reader: reader},
		chat:      llm, messenger: messenger, transcriber: transcriber, clock: clock,
	}
}

func (s *Service) Allowed(ctx context.Context, actorID int64) (bool, error) {
	owners, err := s.analytics.store.Owners(ctx, s.analytics.businessID)
	return slices.Contains(owners, actorID), err
}

func (s *Service) requireOwner(ctx context.Context, actorID int64) error {
	ok, err := s.Allowed(ctx, actorID)
	if err != nil {
		return err
	}
	if !ok {
		return FlowError(ownerOnly)
	}
	return nil
}

func (s *Service) Answer(ctx context.Context, actorID int64, question string) (string, error) {
	if err := s.requireOwner(ctx, actorID); err != nil {
		return "", err
	}
	if s.chat == nil {
		return questionsUnavailable, nil
	}
	question = strings.TrimFunc(question, pythonSpace)
	if question == "" || utf8.RuneCountInString(question) > 4000 {
		return "", FlowError(invalidQuestion)
	}
	if err := llm.Admit(ctx); err != nil {
		return "", err
	}
	at := s.clock.Now()
	return ask(ctx, s.chat, question, at.In(moscow), ownerTools{s.analytics, s.provider, at})
}

func (s *Service) Digest(ctx context.Context, actorID int64) (string, error) {
	if err := s.requireOwner(ctx, actorID); err != nil {
		return "", err
	}
	return s.analytics.dailyDigest(ctx, s.clock.Now())
}

func (s *Service) Unpaid(ctx context.Context, actorID int64) (string, error) {
	if err := s.requireOwner(ctx, actorID); err != nil {
		return "", err
	}
	rep, err := s.analytics.unpaid(ctx, unpaidDays, s.clock.Now())
	return rep.text, err
}

type Voice struct {
	FileID   string
	Duration time.Duration
	FileSize int64
}

type Message struct {
	ActorID int64
	ChatID  int64
	// Command is the parsed Telegram command without slash or bot mention,
	// after validating that the mention targets this bot.
	Command string
	Text    *string
	Voice   *Voice
	// HasState corresponds to an active Telegram FSM state (StateFilter(None) for questions).
	HasState bool
}

type MessageHandler func(context.Context, Message) (handled bool, err error)

// Register attaches the owner commands and the text/voice fallback to the bot router.
func Register(router Router, qa *Service) {
	router.RegisterOwnerQA(qa.handle)
}

func (s *Service) handle(ctx context.Context, msg Message) (bool, error) {
	var text string
	var err error
	switch msg.Command {
	case "ask":
		if msg.Text == nil {
			text, err = s.Answer(ctx, msg.ActorID, "")
		} else {
			text, err = s.Answer(ctx, msg.ActorID, *msg.Text)
		}
	case "digest":
		text, err = s.Digest(ctx, msg.ActorID)
	case "unpaid":
		text, err = s.Unpaid(ctx, msg.ActorID)
	default:
		if msg.HasState || msg.ActorID == 0 || (msg.Voice == nil && (msg.Text == nil || strings.HasPrefix(*msg.Text, "/"))) {
			return false, nil
		}
		allowed, err := s.Allowed(ctx, msg.ActorID)
		if err != nil || !allowed {
			return false, err
		}
		if msg.Text != nil && !strings.HasPrefix(*msg.Text, "/") {
			text, err = s.Answer(ctx, msg.ActorID, *msg.Text)
			return true, s.reply(ctx, msg.ChatID, text, err)
		}
		if msg.Voice.Duration > 240*time.Second || msg.Voice.FileSize > 19_000_000 {
			return true, s.reply(ctx, msg.ChatID, "", FlowError(voiceTooLong))
		}
		if s.transcriber == nil {
			return true, errors.New("owner voice transcriber is unavailable")
		}
		transcript, err := s.transcriber.TranscribeVoice(ctx, msg.Voice.FileID)
		if err != nil {
			return true, err
		}
		text, err = s.Answer(ctx, msg.ActorID, transcript)
		return true, s.reply(ctx, msg.ChatID, text, err)
	}
	return true, s.reply(ctx, msg.ChatID, text, err)
}

func (s *Service) reply(ctx context.Context, chatID int64, text string, err error) error {
	if err != nil {
		var flow FlowError
		if errors.As(err, &flow) {
			return s.messenger.SendMessage(ctx, chatID, flow.Error())
		}
		return err
	}
	for _, part := range messageParts(text) {
		if err := s.messenger.SendMessage(ctx, chatID, part); err != nil {
			return err
		}
	}
	return nil
}

// messageParts mirrors bot.common.send_long, counting Unicode code points.
func messageParts(text string) []string {
	const limit = 3700
	lines := strings.Split(strings.NewReplacer("\r\n", "\n", "\r", "\n", "\v", "\n", "\f", "\n",
		"\u001c", "\n", "\u001d", "\n", "\u001e", "\n", "\u0085", "\n", "\u2028", "\n", "\u2029", "\n").Replace(text), "\n")
	if lines[len(lines)-1] == "" {
		lines = lines[:len(lines)-1]
	}
	var parts []string
	current := ""
	size := 0
	for _, line := range lines {
		runes := []rune(line)
		for len(runes) > limit {
			if current != "" {
				parts = append(parts, current)
				current, size = "", 0
			}
			parts = append(parts, string(runes[:limit]))
			runes = runes[limit:]
		}
		if size+len(runes)+1 > limit {
			parts = append(parts, current)
			current, size = "", 0
		}
		if current != "" {
			current += "\n"
			size++
		}
		current += string(runes)
		size += len(runes)
	}
	if current != "" {
		parts = append(parts, current)
	}
	return parts
}
