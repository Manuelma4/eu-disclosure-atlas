package delivery

import (
	"context"
	"testing"

	"github.com/Manuelma4/eu-disclosure-atlas/services/alerts/internal/store"
	"github.com/Manuelma4/eu-disclosure-atlas/services/alerts/internal/testutil"
)

func TestDeliveryDiagnosticCanBeStored(t *testing.T) {
	ctx := context.Background()
	s := testutil.Store(t, "diagnostic_text")
	target := "operator@example.test"
	rule, err := s.CreateRule(ctx, "operator", store.Rule{Name: "Diagnostic test", Email: &target})
	if err != nil {
		t.Fatal(err)
	}
	filing := "synthetic:1"
	id := NotificationID(rule.ID, filing, "email")
	if _, err := s.EnsureDelivery(ctx, store.Delivery{ID: id, Owner: "operator", RuleID: rule.ID,
		FilingID: filing, Channel: "email", Target: target}); err != nil {
		t.Fatal(err)
	}
	message := truncate("provider\x00 unavailable", 500)
	if err := s.RecordAttempt(ctx, id, "retrying", nil, &message); err != nil {
		t.Fatal(err)
	}
	recorded, err := s.GetDelivery(ctx, id)
	if err != nil || recorded.LastError == nil || *recorded.LastError != "provider unavailable" {
		t.Fatalf("stored diagnostic: %v, %v", recorded.LastError, err)
	}
}
