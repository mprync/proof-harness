// Send one reminder half an hour after it was asked for, and tell which day it is.
// FAULT sends it a second time, so many seconds after the first.
package main

import (
	"fmt"
	"net"
	"net/http"
	"os"
	"strings"
	"sync/atomic"
	"time"
)

var sent atomic.Bool

func send() {
	reply, err := http.Post(os.Getenv("MAIL_URL")+"/send", "text/plain", strings.NewReader("Your car is ready"))
	if err != nil {
		panic(err)
	}
	reply.Body.Close()
	sent.Store(true)
}

func remind() {
	time.Sleep(30 * time.Minute)
	send()
	if more, err := time.ParseDuration(os.Getenv("FAULT")); err == nil {
		time.Sleep(more)
		send()
	}
}

func heartbeat() {
	for range time.Tick(time.Second) {
	}
}

func main() {
	http.HandleFunc("/reminder", func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			sent.Store(false)
			go remind()
		}
		fmt.Fprintf(w, `{"day": %q, "sent": %v}`, time.Now().UTC().Format(time.DateOnly), sent.Load())
	})
	go heartbeat()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		panic(err)
	}
	fmt.Printf("http://%s\n", listener.Addr())
	panic(http.Serve(listener, nil))
}
