package rules

import (
	"reflect"
	"testing"
	"time"

	"github.com/Manuelma4/eu-disclosure-atlas/services/alerts/internal/store"
)

const (
	alertEvaluationsPerBatch = 240
	alertMatchesPerBatch     = 128
)

type evaluationCase struct {
	raw    []byte
	filing Filing
	rules  []store.Rule
}

func alertEvaluationCases(t testing.TB) []evaluationCase {
	t.Helper()
	seen := time.Date(2026, 10, 2, 22, 0, 0, 0, time.UTC)
	lei, watchlist := "549300EXAMPLE0000155", "w1"
	amount, highMinimum := 150_000.0, 200_000.0
	cases := []evaluationCase{
		{
			raw: []byte(`{"id":"synthetic-1","source":"fixture","issuer_name":"Example","instrument_type":"share","first_seen_at":"2026-10-02T22:00:00Z","country":"SE","role":"ceo","nature":"buy","issuer_lei":"549300EXAMPLE0000155","amount_eur":150000,"open_market":true}`),
			filing: Filing{ID: "synthetic-1", Source: "fixture", IssuerName: "Example", InstrumentType: "share",
				FirstSeenAt: seen, Country: "SE", Role: "ceo", Nature: "buy",
				IssuerLEI: &lei, AmountEUR: &amount, OpenMarket: true},
		},
		{
			raw: []byte(`{"id":"synthetic-2","source":"fixture","issuer_name":"Example","instrument_type":"share","first_seen_at":"2026-10-02T22:00:00Z","country":"FR","role":"cfo","nature":"sell","issuer_lei":"549300EXAMPLE0000155","amount_eur":150000,"open_market":true}`),
			filing: Filing{ID: "synthetic-2", Source: "fixture", IssuerName: "Example", InstrumentType: "share",
				FirstSeenAt: seen, Country: "FR", Role: "cfo", Nature: "sell",
				IssuerLEI: &lei, AmountEUR: &amount, OpenMarket: true},
		},
		{
			raw: []byte(`{"id":"synthetic-3","source":"fixture","issuer_name":"Example","instrument_type":"share","first_seen_at":"2026-10-02T22:00:00Z","country":"DE","role":"chair","nature":"grant","issuer_lei":"549300EXAMPLE0000155","amount_eur":150000,"open_market":false}`),
			filing: Filing{ID: "synthetic-3", Source: "fixture", IssuerName: "Example", InstrumentType: "share",
				FirstSeenAt: seen, Country: "DE", Role: "chair", Nature: "grant",
				IssuerLEI: &lei, AmountEUR: &amount},
		},
		{
			raw: []byte(`{"id":"synthetic-4","source":"fixture","issuer_name":"Example","instrument_type":"share","first_seen_at":"2026-10-02T22:00:00Z","country":"SE","role":"ceo","nature":"buy","issuer_lei":null,"amount_eur":null,"open_market":true}`),
			filing: Filing{ID: "synthetic-4", Source: "fixture", IssuerName: "Example", InstrumentType: "share",
				FirstSeenAt: seen, Country: "SE", Role: "ceo", Nature: "buy", OpenMarket: true},
		},
	}
	groups := []struct {
		rule store.Rule
		want [4]bool
	}{
		{store.Rule{Enabled: true}, [4]bool{true, true, true, true}},
		{store.Rule{Enabled: true, Natures: []string{"buy"}, Countries: []string{"SE", "FR"}}, [4]bool{true, false, false, true}},
		{store.Rule{Enabled: true, Roles: []string{"ceo", "cfo"}, Countries: []string{"AT", "BE", "DE", "DK", "ES", "FI", "FR", "SE"},
			MinAmountEUR: &highMinimum}, [4]bool{}},
		{store.Rule{Enabled: true, WatchlistID: &watchlist, OpenMarketOnly: true, MinAmountEUR: &amount}, [4]bool{true, true, false, false}},
	}
	wantCandidates := [4]int{64, 64, 64, 48}
	wantMatches := [4]int{48, 32, 16, 32}
	totalCandidates, totalMatches := 0, 0
	for i := range cases {
		input := &cases[i]
		decoded, err := Decode(input.raw)
		if err != nil || !reflect.DeepEqual(decoded, input.filing) {
			t.Fatalf("filing %d: decoded %+v, want %+v, error %v", i, decoded, input.filing, err)
		}
		input.filing = decoded
		matches := 0
		for range 16 {
			for _, group := range groups {
				// Store preselection omits watchlist rules for a filing without an LEI.
				if input.filing.IssuerLEI == nil && group.rule.WatchlistID != nil {
					continue
				}
				if got := Match(group.rule, input.filing); got != group.want[i] {
					t.Fatalf("filing %d rule %d: got %v, want %v", i, len(input.rules), got, group.want[i])
				}
				input.rules = append(input.rules, group.rule)
				if group.want[i] {
					matches++
				}
			}
		}
		if len(input.rules) != wantCandidates[i] || matches != wantMatches[i] {
			t.Fatalf("filing %d: got %d candidates and %d matches, want %d and %d",
				i, len(input.rules), matches, wantCandidates[i], wantMatches[i])
		}
		totalCandidates += len(input.rules)
		totalMatches += matches
	}
	if totalCandidates != alertEvaluationsPerBatch || totalMatches != alertMatchesPerBatch {
		t.Fatalf("batch has %d candidates and %d matches", totalCandidates, totalMatches)
	}
	return cases
}

func TestAlertEvaluationFixture(t *testing.T) {
	alertEvaluationCases(t)
}

// BenchmarkAlertEvaluation measures four filings per operation in each stage.
func BenchmarkAlertEvaluation(b *testing.B) {
	fixtures := alertEvaluationCases(b)
	b.Run("DecodeOnly", func(b *testing.B) {
		wantIDBytes := 0
		for _, input := range fixtures {
			wantIDBytes += len(input.filing.ID)
		}
		idBytes := 0
		b.ReportAllocs()
		for b.Loop() {
			for _, input := range fixtures {
				filing, err := Decode(input.raw)
				if err != nil {
					b.Fatal(err)
				}
				idBytes += len(filing.ID)
			}
		}
		if idBytes != wantIDBytes*b.N {
			b.Fatalf("decoded %d ID bytes, want %d", idBytes, wantIDBytes*b.N)
		}
		b.ReportMetric(float64(len(fixtures)), "filings/op")
	})
	b.Run("MatchOnly", func(b *testing.B) {
		matches := 0
		b.ReportAllocs()
		for b.Loop() {
			for _, input := range fixtures {
				for _, rule := range input.rules {
					if Match(rule, input.filing) {
						matches++
					}
				}
			}
		}
		if matches != alertMatchesPerBatch*b.N {
			b.Fatalf("got %d matches, want %d", matches, alertMatchesPerBatch*b.N)
		}
		b.ReportMetric(float64(len(fixtures)), "filings/op")
		b.ReportMetric(alertEvaluationsPerBatch, "rules/op")
	})
	b.Run("DecodeThenMatch", func(b *testing.B) {
		matches := 0
		b.ReportAllocs()
		for b.Loop() {
			for _, input := range fixtures {
				filing, err := Decode(input.raw)
				if err != nil {
					b.Fatal(err)
				}
				for _, rule := range input.rules {
					if Match(rule, filing) {
						matches++
					}
				}
			}
		}
		if matches != alertMatchesPerBatch*b.N {
			b.Fatalf("got %d matches, want %d", matches, alertMatchesPerBatch*b.N)
		}
		b.ReportMetric(float64(len(fixtures)), "filings/op")
		b.ReportMetric(alertEvaluationsPerBatch, "rules/op")
	})
}
