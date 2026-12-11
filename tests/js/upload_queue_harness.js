// 1.2.3: runs the page's upload queue (sendUpload/runUpload/pumpUploads) against a fake XMLHttpRequest.
const fs = require("fs");
const page = fs.readFileSync(process.argv[2], "utf8");
const start = page.indexOf("// 1.2.3: an upload goes by XHR");
const end = page.indexOf("function deleteUpload(item) {");
if (start < 0 || end < 0) { console.log(JSON.stringify({error: "queue code not found"})); process.exit(1); }
const code = page.slice(start, end);
const stats = {active: 0, maxActive: 0, requests: 0, retryAfterSeen: []};
class FakeXHR {
  constructor() { this.upload = {}; this.headers = {}; }
  open(method, url) { this.url = url; }
  setRequestHeader(k, v) { this.headers[k] = v; }
  send() {
    stats.requests++; stats.active++; stats.maxActive = Math.max(stats.maxActive, stats.active);
    const n = stats.requests;
    setTimeout(() => this.upload.onprogress && this.upload.onprogress({lengthComputable: true, loaded: 50, total: 100}), 5);
    this.timer = setTimeout(() => {
      stats.active--;
      if (n === 2) { this.status = 429; this.responseText = '{"detail":"busy"}'; this.retryAfter = "1"; }   // one busy answer, retried
      else { this.status = 201; this.responseText = JSON.stringify({id: "id" + n}); }
      this.onload();
    }, 30);
  }
  getResponseHeader(name) { if (name === "Retry-After" && this.retryAfter) { stats.retryAfterSeen.push(this.retryAfter); return this.retryAfter; } return null; }
  abort() { clearTimeout(this.timer); stats.active--; this.onabort(); }
}
const pendingImages = [];
const factory = new Function("XMLHttpRequest", "getToken", "REMOTE_CSRF", "REMOTE_OWNER", "AuthError", "deleteUpload", "updateImages",
  "pendingImages", "UPLOAD_PARALLEL", code + "\nreturn {pumpUploads};");
class AuthError extends Error {}
const lib = factory(FakeXHR, () => "tok", "", false, AuthError, () => {}, () => {}, pendingImages, 3);
const items = [];
for (let i = 0; i < 8; i++) items.push({bot: "b", isImage: false, file: {name: "f" + i + ".pdf"}, blob: {name: "f" + i + ".pdf", type: "application/pdf"}, abort: new AbortController()});
const cancelled = items[7];
for (const item of items) pendingImages.push(item);
// × on the last one while it still waits in the queue (the page's removeImage does this)
cancelled.removed = true; cancelled.abort.abort(); pendingImages.splice(pendingImages.indexOf(cancelled), 1);
lib.pumpUploads();
const finish = () => {
  if (items.slice(0, 7).every((it) => it.id || it.error)) {
    console.log(JSON.stringify({maxActive: stats.maxActive, requests: stats.requests, ids: items.map((it) => it.id || null),
      errors: items.map((it) => it.error || null), percentSeen: items.some((it) => it.percent === 50 || it.percent === 100),
      retryAfterSeen: stats.retryAfterSeen}));
    process.exit(0);
  }
  setTimeout(finish, 50);
};
setTimeout(finish, 100);
