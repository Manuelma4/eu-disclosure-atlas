package delivery

import (
	"strings"
	"testing"
	"unicode/utf8"
)

func TestTruncatePreservesUTF8(t *testing.T) {
	prefix := strings.Repeat("a", 499)
	for _, test := range []struct{ input, want string }{
		{prefix + "é", prefix},
		{strings.Repeat("a", 498) + "é" + "!", strings.Repeat("a", 498) + "é"},
		{"short\xff text", "short text"},
	} {
		got := truncate(test.input, 500)
		if got != test.want || !utf8.ValidString(got) || len(got) > 500 {
			t.Fatalf("got %q (%d bytes), want %q", got, len(got), test.want)
		}
	}
}
