// Package listen serves HTTP beside the runner's main work.
package listen

import (
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"time"
)

// Serve answers on every address, IPv4 and IPv6, in the background.
func Serve(port int, handler http.Handler) error {
	listener, err := net.Listen("tcp", fmt.Sprintf(":%d", port))
	if err != nil {
		return err
	}
	server := &http.Server{
		Handler:           handler,
		ReadTimeout:       5 * time.Second,
		ReadHeaderTimeout: 5 * time.Second,
		WriteTimeout:      30 * time.Second,
		IdleTimeout:       60 * time.Second,
		MaxHeaderBytes:    64 << 10,
	}
	go func() { slog.Error("stopped serving", "port", port, "error", server.Serve(listener)) }()
	return nil
}
