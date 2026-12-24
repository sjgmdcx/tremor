// Package signed says who really approved an experiment. It is tremor.sshsig and
// tremor.signed_approval in Go.
package signed

import (
	"bytes"
	"crypto/rsa"
	"crypto/sha256"
	"crypto/sha512"
	"encoding/base64"
	"encoding/binary"
	"fmt"
	"slices"
	"strings"

	"golang.org/x/crypto/ssh"

	"tremor/runner-go/internal/pyjson"
)

const (
	magic       = "SSHSIG"
	beginMarker = "-----BEGIN SSH SIGNATURE-----"
	endMarker   = "-----END SSH SIGNATURE-----"
	minRSABits  = 2048
)

var keyTypes = []string{
	ssh.KeyAlgoED25519, ssh.KeyAlgoECDSA256, ssh.KeyAlgoECDSA384, ssh.KeyAlgoECDSA521, ssh.KeyAlgoRSA,
}

// ParseKey reads one line of a .pub file. The comment is ignored.
func ParseKey(line string) (ssh.PublicKey, error) {
	if strings.Contains(line, "PRIVATE KEY") {
		return nil, fmt.Errorf("this is a private key; give the line from the .pub file")
	}
	parts := strings.Fields(line)
	if len(parts) < 2 {
		return nil, fmt.Errorf("not an SSH public key: expected a type and base64 data")
	}
	if !slices.Contains(keyTypes, parts[0]) {
		return nil, fmt.Errorf("%s keys are not accepted; use one of %s", parts[0], strings.Join(keyTypes, ", "))
	}
	blob, err := base64.StdEncoding.DecodeString(parts[1])
	if err != nil {
		return nil, fmt.Errorf("not an SSH public key: %w", err)
	}
	key, err := ssh.ParsePublicKey(blob)
	if err != nil {
		return nil, fmt.Errorf("not an SSH public key: %w", err)
	}
	if key.Type() != parts[0] {
		return nil, fmt.Errorf("not an SSH public key: it says %s and holds %s", parts[0], key.Type())
	}
	if crypto, ok := key.(ssh.CryptoPublicKey); ok {
		if public, ok := crypto.CryptoPublicKey().(*rsa.PublicKey); ok && public.N.BitLen() < minRSABits {
			return nil, fmt.Errorf("RSA keys need at least %d bits", minRSABits)
		}
	}
	return key, nil
}

// reader takes SSH wire format apart. After the first problem it only returns nothing.
type reader struct {
	data []byte
	err  error
}

func (r *reader) take(count uint32) []byte {
	if r.err != nil || uint64(len(r.data)) < uint64(count) {
		r.err = fmt.Errorf("the signature is cut short")
		return nil
	}
	value := r.data[:count]
	r.data = r.data[count:]
	return value
}

func (r *reader) number() uint32 {
	if raw := r.take(4); raw != nil {
		return binary.BigEndian.Uint32(raw)
	}
	return 0
}

func (r *reader) text() []byte { return r.take(r.number()) }

func (r *reader) end() error {
	if r.err == nil && len(r.data) > 0 {
		r.err = fmt.Errorf("the signature has extra data at the end")
	}
	return r.err
}

func dearmour(text string) ([]byte, error) {
	lines := strings.Split(strings.TrimSpace(text), "\n")
	for i := range lines {
		lines[i] = strings.TrimSpace(lines[i])
	}
	if len(lines) < 3 || lines[0] != beginMarker || lines[len(lines)-1] != endMarker {
		return nil, fmt.Errorf("not an SSH signature")
	}
	data, err := base64.StdEncoding.DecodeString(strings.Join(lines[1:len(lines)-1], ""))
	if err != nil {
		return nil, fmt.Errorf("not an SSH signature: %w", err)
	}
	return data, nil
}

func signedData(namespace, digestName string, message []byte) ([]byte, error) {
	var digest []byte
	switch digestName {
	case "sha256":
		sum := sha256.Sum256(message)
		digest = sum[:]
	case "sha512":
		sum := sha512.Sum512(message)
		digest = sum[:]
	default:
		return nil, fmt.Errorf("hash %s is not accepted", pyjson.Quote(digestName))
	}
	out := []byte(magic)
	for _, part := range [][]byte{[]byte(namespace), nil, []byte(digestName), digest} {
		out = binary.BigEndian.AppendUint32(out, uint32(len(part)))
		out = append(out, part...)
	}
	return out, nil
}

// Verify is nil only if the key signed the message for the namespace, in the format that
// ssh-keygen -Y sign writes (OpenSSH's PROTOCOL.sshsig).
func Verify(key ssh.PublicKey, signature string, message []byte, namespace string) error {
	raw, err := dearmour(signature)
	if err != nil {
		return err
	}
	outer := &reader{data: raw}
	if string(outer.take(uint32(len(magic)))) != magic {
		return fmt.Errorf("not an SSH signature")
	}
	if version := outer.number(); outer.err == nil && version != 1 {
		return fmt.Errorf("this version of the SSH signature format is not known")
	}
	signer, madeFor := outer.text(), string(outer.text())
	outer.text() // reserved, and ignored as the format says
	digestName := string(outer.text())
	inner := &reader{data: outer.text()}
	if err := outer.end(); err != nil {
		return err
	}
	format, blob := string(inner.text()), inner.text()
	if err := inner.end(); err != nil {
		return err
	}
	if madeFor != namespace {
		return fmt.Errorf("the signature was made for %s, not %s", pyjson.Quote(madeFor), pyjson.Quote(namespace))
	}
	if !bytes.Equal(signer, key.Marshal()) {
		return fmt.Errorf("the signature was made by another key")
	}
	data, err := signedData(madeFor, digestName, message)
	if err != nil {
		return err
	}
	// An RSA signature may name SHA-1, which this never accepts. Other keys have one format.
	accepted := format == key.Type()
	if key.Type() == ssh.KeyAlgoRSA {
		accepted = format == ssh.KeyAlgoRSASHA256 || format == ssh.KeyAlgoRSASHA512
	}
	if !accepted {
		return fmt.Errorf("%s signatures are not accepted for %s keys", pyjson.Quote(format), key.Type())
	}
	if key.Verify(data, &ssh.Signature{Format: format, Blob: blob}) != nil {
		return fmt.Errorf("the signature does not match what it should cover")
	}
	return nil
}
