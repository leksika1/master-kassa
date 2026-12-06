package main

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"os/signal"
	"sync"
	"syscall"
	"time"

	"github.com/leksika1/master-kassa/go/internal/bot"
	"github.com/leksika1/master-kassa/go/internal/codifier"
	"github.com/leksika1/master-kassa/go/internal/config"
	"github.com/leksika1/master-kassa/go/internal/db"
	"github.com/leksika1/master-kassa/go/internal/llm"
	"github.com/leksika1/master-kassa/go/internal/mcp"
	"github.com/leksika1/master-kassa/go/internal/rules"
	"github.com/leksika1/master-kassa/go/internal/services"
	"github.com/leksika1/master-kassa/go/internal/stt"
	"github.com/leksika1/master-kassa/go/internal/worker"
)

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if err := run(ctx); err != nil && ctx.Err() == nil {
		slog.Error("startup_failed", "reason", err.Error())
		os.Exit(1)
	}
}
func run(ctx context.Context) error {
	s, err := config.Load()
	if err != nil {
		return err
	}
	if s.TelegramToken == "" {
		return errors.New("Укажите TELEGRAM_BOT_TOKEN.")
	}
	if len(s.Masters) == 0 {
		return errors.New("Укажите MASTER_TG_IDS.")
	}
	if s.MCPMode == "real" && (s.MCPToken == "" || s.LLMKey == "" || s.LLMModel == "") {
		return errors.New("Укажите YOOKASSA_MCP_TOKEN, LLM_API_KEY и LLM_MODEL.")
	}
	if (s.LLMKey == "") != (s.LLMModel == "") {
		return errors.New("Укажите LLM_API_KEY и LLM_MODEL вместе.")
	}
	if s.STTMode == "api" && s.STTKey == "" {
		return errors.New("Укажите STT_API_KEY для STT_MODE=api.")
	}
	catalog, err := codifier.Load(config.LocalPath(s.CodifierPath))
	if err != nil {
		return fmt.Errorf("invalid codifier: %w", err)
	}
	args, err := mcp.LoadArguments(config.LocalPath(s.MCPSchema))
	if err != nil {
		return err
	}
	var provider mcp.Transport
	var fake *mcp.Fake
	if s.MCPMode == "fake" {
		fake = mcp.NewFake()
		provider = fake
	} else if provider, err = mcp.NewReal(s.MCPURL, s.MCPToken, s.MCPTimeout, s.MCPAttempts); err != nil {
		return err
	}

	llmHTTP := config.HTTPClient(s.LLMProxy, 35*time.Second)
	defer llmHTTP.CloseIdleConnections()
	var llmClient llm.Completer
	var chat *llm.Client
	if s.LLMKey != "" {
		chat = &llm.Client{HTTP: llmHTTP, Base: s.LLMBase, Key: s.LLMKey, Model: s.LLMModel, Redact: s.MCPToken}
		llmClient = chat
	}
	var speech stt.Transcriber = stt.Local{Model: s.STTModel, Device: s.STTDevice, ComputeType: s.STTComputeType, CPUThreads: s.STTCPUThreads, Timeout: s.STTTimeout}
	if s.STTMode == "api" {
		sttHTTP := config.HTTPClient(s.LLMProxy, 60*time.Second)
		defer sttHTTP.CloseIdleConnections()
		speech = stt.API{HTTP: sttHTTP, Base: s.STTBase, Key: s.STTKey, Model: s.STTModel}
	}

	telegramHTTP := config.HTTPClient(s.TelegramProxy, 60*time.Second)
	defer telegramHTTP.CloseIdleConnections()
	api := &bot.API{HTTP: telegramHTTP, Base: s.TelegramBase, Token: s.TelegramToken}
	profile, err := api.Me(ctx)
	if err != nil {
		return err
	}
	if s.ReturnURL == "https://t.me/" {
		s.ReturnURL += profile.Username
	}
	connect, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	store, err := db.Open(connect, s.DatabaseURL)
	if err != nil {
		return err
	}
	defer store.Close()
	locked, err := store.RuntimeLock(connect)
	if err != nil {
		return err
	}
	defer func() { _ = locked.Hijack().Close(context.Background()) }()
	business, err := services.Bootstrap(connect, store, s, catalog)
	if err != nil {
		slog.Error("business_bootstrap_failed", "type", fmt.Sprintf("%T", err))
		return errors.New("Не удалось загрузить сервис из PostgreSQL. Проверьте миграции Alembic.")
	}
	orders := &services.Orders{DB: store, BusinessID: business, Catalog: catalog, Parser: llm.Parser{Client: llmClient}}
	guard := rules.New(store, provider, s.ReturnURL, args)
	billing := &services.Billing{Orders: orders, Guard: guard}
	poller := &worker.Poller{DB: store, Guard: guard, BusinessID: business, Interval: s.PollInterval, ReminderAfter: s.ReminderAfter}
	delivery := &bot.Delivery{DB: store, API: api, BusinessID: business, Fake: fake != nil}
	runner := &bot.Runtime{API: api, BotName: profile.Username, BotID: profile.ID, Updates: db.TelegramUpdates{DB: store, BotID: profile.ID}, Orders: orders, Billing: billing, Poller: poller, Speech: speech, Fake: fake}

	if err := runner.RegisterFeatures(connect, s, chat); err != nil {
		return err
	}
	runCtx, abort := context.WithCancel(context.WithoutCancel(ctx))
	defer abort()
	workers, cancelWorkers := context.WithCancel(ctx)
	defer cancelWorkers()
	var tasks sync.WaitGroup
	tasks.Go(func() { poller.Run(workers) })
	tasks.Go(func() { delivery.Run(workers) })
	pollDone, lockDone := make(chan error, 1), make(chan error, 1)
	tasks.Go(func() { pollDone <- runner.RunWithShutdown(runCtx, ctx) })
	tasks.Go(func() { lockDone <- db.WatchRuntimeLock(workers, locked) })
	select {
	case err = <-pollDone:
		cancelWorkers()
	case err = <-lockDone:
		cancelWorkers()
		if ctx.Err() == nil {
			abort()
		}
		if pollErr := <-pollDone; ctx.Err() != nil {
			err = pollErr
		}
	}
	tasks.Wait()
	if ctx.Err() != nil && errors.Is(err, context.Canceled) {
		return nil
	}
	return err
}
