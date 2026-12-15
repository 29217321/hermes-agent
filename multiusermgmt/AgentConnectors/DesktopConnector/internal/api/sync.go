package api

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"net/http"
	"time"

	"desktopconnector/internal/datastore"
	"desktopconnector/internal/pathsec"
	"desktopconnector/internal/pb"
	"desktopconnector/internal/tunnel"
	"desktopconnector/internal/wire"
)

const syncMaxDepth = 16

type syncedFile struct {
	Path     string `json:"path"`
	StoredAs string `json:"stored_as"`
	Size     uint64 `json:"size"`
	SHA256   string `json:"sha256,omitempty"`
	Skipped  bool   `json:"skipped,omitempty"` // unchanged since the last sync
	Error    string `json:"error,omitempty"`
}

type syncJob struct {
	h         *handler
	ss        *tunnel.Session
	ctx       context.Context
	userID    string
	files     []syncedFile
	bytes     uint64
	failed    int
	truncated bool
}

// sync copies a file, or with recursive=1 a directory tree, from the client
// into this client's data dir on the server:
//
//	POST /internal/v1/clients/{id}/sync?path=C:/Users/alice/Share/Reports&recursive=1
//
// Files keep the client's path below <client dir>/files/ and its modification
// time; unchanged files (same size and mtime) are skipped. Symbolic links and
// junctions are not followed. Per-file errors are reported and the sync goes on.
func (h *handler) sync(w http.ResponseWriter, r *http.Request) {
	ss, ok := h.session(w, r)
	if !ok {
		return
	}
	p, ok := h.resolvePath(w, ss, r.URL.Query().Get("path"), false)
	if !ok {
		return
	}
	recursive := parseBool(r.URL.Query().Get("recursive"))
	fi, err := ss.StatFile(r.Context(), p)
	if err != nil {
		h.rpcErr(w, ss, err)
		return
	}
	if fi.GetIsDir() && !recursive {
		writeErr(w, http.StatusBadRequest, "is_directory", "path is a directory; add recursive=1 to sync the tree")
		return
	}
	b := ss.Binding()
	j := &syncJob{h: h, ss: ss, ctx: r.Context(), userID: b.UserID}
	start := time.Now()
	if fi.GetIsDir() {
		err = j.dir(p, 0)
	} else {
		j.file(p, fi)
	}
	status := "ok"
	if err != nil {
		status = "error: " + err.Error()
	} else if j.failed > 0 || j.truncated {
		status = fmt.Sprintf("partial: %d failed, truncated=%v", j.failed, j.truncated)
	}
	ss.LogActivity(datastore.Activity{Event: "sync", Path: p, Bytes: j.bytes, Status: status,
		Detail: fmt.Sprintf("%d files, recursive=%v, %s", len(j.files), recursive, time.Since(start).Round(time.Millisecond))})
	if err != nil && len(j.files) == 0 {
		h.rpcErr(w, ss, err)
		return
	}
	synced, skipped := 0, 0
	for _, f := range j.files {
		switch {
		case f.Error != "":
		case f.Skipped:
			skipped++
		default:
			synced++
		}
	}
	resp := map[string]any{
		"client_id": ss.ClientID, "user_id": b.UserID, "user_verified": b.Verified, "path": p,
		"data_dir": ss.ClientDir(), "files": j.files, "synced": synced, "skipped": skipped, "failed": j.failed,
		"bytes": j.bytes, "truncated": j.truncated,
	}
	if err != nil {
		resp["error"] = err.Error()
	}
	writeJSON(w, http.StatusOK, resp)
}

// dir walks a directory. Only transport failures abort the walk.
func (j *syncJob) dir(p string, depth int) error {
	if depth > syncMaxDepth {
		j.truncated = true
		return nil
	}
	res, err := j.ss.ListDirectory(j.ctx, p, 5000)
	if err != nil {
		if wire.CodeOf(err) != pb.ErrorCode_ERROR_CODE_UNSPECIFIED {
			j.files = append(j.files, syncedFile{Path: p, Error: err.Error()})
			j.failed++
			return nil
		}
		return err
	}
	if res.GetTruncated() {
		j.truncated = true
	}
	for _, e := range res.GetEntries() {
		if j.truncated && len(j.files) >= j.h.opt.SyncMaxFiles {
			return nil
		}
		// Never trust agent paths: the entry must be inside a root and below p.
		canon, root, err := j.ss.Roots.Resolve(e.GetPath())
		if err != nil || !pathsec.Within(canon, p, root.Flavor) || len(canon) == len(p) || e.GetIsLink() {
			continue
		}
		if e.GetIsDir() {
			if err := j.dir(canon, depth+1); err != nil {
				return err
			}
			continue
		}
		j.file(canon, e)
	}
	return nil
}

// file stores one file unless limits are reached or it is unchanged.
func (j *syncJob) file(p string, fi *pb.FileInfo) {
	size := fi.GetSize()
	if len(j.files) >= j.h.opt.SyncMaxFiles || j.bytes+size > uint64(j.h.opt.SyncMaxBytes) {
		j.truncated = true
		return
	}
	store := j.h.srv.Store()
	target, err := store.FilePath(j.userID, j.ss.ClientID, p)
	if err != nil {
		j.files = append(j.files, syncedFile{Path: p, Error: err.Error()})
		j.failed++
		return
	}
	mtime := time.Unix(0, fi.GetMtimeUnixNano())
	f := syncedFile{Path: p, StoredAs: target, Size: size}
	if datastore.Unchanged(target, size, mtime) {
		f.Skipped = true
		j.files = append(j.files, f)
		return
	}
	sum := sha256.New()
	err = store.StoreFile(target, mtime, func(w io.Writer) error {
		return j.ss.Pull(j.ctx, p, 0, size, fi, io.MultiWriter(w, sum))
	})
	if err != nil {
		f.Error = err.Error()
		if errors.Is(err, tunnel.ErrSessionClosed) {
			f.Error = "client disconnected"
		}
		j.failed++
	} else {
		f.SHA256 = hex.EncodeToString(sum.Sum(nil))
		j.bytes += size
	}
	j.files = append(j.files, f)
}
