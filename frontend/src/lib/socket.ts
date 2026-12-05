// Reconnecting WebSocket with ping/pong clock sync against the server.

export type LinkStatus = "connecting" | "connected" | "offline";

export interface SocketOptions {
  path: string;                       // e.g. "/ws/dashboard"
  onMessage: (msg: any) => void;
  onStatus?: (s: LinkStatus) => void;
}

export class ReconnectingSocket {
  private ws: WebSocket | null = null;
  private backoff = 500;
  private pingTimer: number | undefined;
  private retryTimer: number | undefined;
  private lastMessage = 0;
  private closed = false;
  /** server_time - local_time, in seconds, from the best (shortest round trip) sample */
  offset = 0;
  rttMs: number | null = null;
  private bestRtt = Infinity;
  status: LinkStatus = "connecting";

  constructor(private opts: SocketOptions) {
    document.addEventListener("visibilitychange", this.onVisible);
    this.connect();
  }

  /** back in front: give the link a fresh 6 s to answer a ping before judging it dead */
  private onVisible = () => {
    if (document.hidden || this.ws?.readyState !== WebSocket.OPEN) return;
    this.lastMessage = Date.now();
    this.ping();
  };

  private url(): string {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    return `${proto}//${location.host}${this.opts.path}`;
  }

  private setStatus(s: LinkStatus) {
    if (this.status !== s) {
      this.status = s;
      this.opts.onStatus?.(s);
    }
  }

  private connect() {
    if (this.closed) return;
    this.setStatus("connecting");
    const ws = new WebSocket(this.url());
    this.ws = ws;
    ws.onopen = () => {
      this.backoff = 500;
      this.lastMessage = Date.now();
      this.setStatus("connected");
      this.ping();
      window.clearInterval(this.pingTimer);
      this.pingTimer = window.setInterval(() => {
        // dead link; not judged while the tab is hidden, where the browser runs this timer only about
        // once a minute (the gap would look dead and the screen would drop and miss ball messages)
        if (!document.hidden && Date.now() - this.lastMessage > 6000) ws.close();
        else this.ping();
      }, 2000);
    };
    ws.onmessage = (ev) => {
      this.lastMessage = Date.now();
      const msg = JSON.parse(ev.data);
      if (msg.type === "pong" && typeof msg.t0 === "number") {
        const now = Date.now();
        const rtt = now - msg.t0;
        this.rttMs = rtt;
        if (rtt <= this.bestRtt * 1.5) {
          this.bestRtt = Math.min(this.bestRtt, rtt);
          this.offset = msg.server_time - (msg.t0 + rtt / 2) / 1000;
        }
      }
      this.opts.onMessage(msg);
    };
    ws.onclose = () => {
      window.clearInterval(this.pingTimer);
      if (this.closed) return;
      this.setStatus("offline");
      this.retryTimer = window.setTimeout(() => this.connect(), this.backoff);
      this.backoff = Math.min(this.backoff * 2, 5000);
    };
    ws.onerror = () => ws.close();
  }

  private ping() {
    this.send({ type: "ping", t0: Date.now() });
  }

  send(msg: unknown): boolean {
    if (this.ws?.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify(msg));
      return true;
    }
    return false;
  }

  /** Server time (seconds) → local performance-free epoch ms. */
  serverToLocalMs(serverSeconds: number): number {
    return (serverSeconds - this.offset) * 1000;
  }

  close() {
    this.closed = true;
    document.removeEventListener("visibilitychange", this.onVisible);
    window.clearInterval(this.pingTimer);
    window.clearTimeout(this.retryTimer);
    this.ws?.close();
  }
}
