// The trial's only way to the owner's proxy. A sandbox cannot look inside a proxy connection, and the
// owner's proxy tunnels to any port, so the sandbox allows this forwarder's port instead: it accepts
// CONNECT to port 443 only and chains to the upstream proxy. It runs inside the runner process, so it ends
// with the trial however that ends. It logs nothing.
import http from "node:http";

const PROXY_VARS = ["HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"];
const TARGET = /^(?:\[[0-9a-f:.]+\]|[a-z0-9._-]+):443$/i;

// Starts the forwarder for the proxy in `env` and points env's proxy variables at it. Resolves to its port,
// or null when env names no proxy; rejects when it cannot start.
export async function forwardProxy(env) {
  const url = PROXY_VARS.map((k) => env[k]).find(Boolean);
  for (const k of ["ALL_PROXY", "all_proxy"]) delete env[k];
  if (!url) return null;
  if (!URL.canParse(url) || new URL(url).protocol !== "http:") throw new Error("the proxy must be an http:// address");
  const up = new URL(url);
  const headers = {};
  if (up.username) {
    const login = `${decodeURIComponent(up.username)}:${decodeURIComponent(up.password)}`;
    headers["Proxy-Authorization"] = `Basic ${Buffer.from(login).toString("base64")}`;
  }

  const refuse = (socket, status) => socket.end(`HTTP/1.1 ${status}\r\nConnection: close\r\n\r\n`);
  const server = http.createServer((req, res) => { res.writeHead(403, { Connection: "close" }); res.end(); });
  server.on("clientError", (_, socket) => socket.destroy());
  server.on("connect", (req, client, head) => {
    client.on("error", () => client.destroy());
    if (!TARGET.test(req.url)) return refuse(client, "403 Forbidden");
    const ask = http.request({ host: up.hostname.replace(/^\[|\]$/g, ""), port: up.port || 80, method: "CONNECT", path: req.url,
      headers: { Host: req.url, ...headers }, agent: false });
    client.on("close", () => ask.destroy());
    ask.on("error", () => refuse(client, "502 Bad Gateway"));
    ask.on("connect", (res, remote, early) => {
      remote.on("error", () => client.destroy());
      // Only an open tunnel is joined: on a refused one the client could ask the upstream for another target.
      if (res.statusCode !== 200) { remote.destroy(); return refuse(client, "502 Bad Gateway"); }
      client.on("close", () => remote.destroy());
      remote.on("close", () => client.destroy());
      client.write("HTTP/1.1 200 Connection Established\r\n\r\n");
      client.write(early);
      remote.write(head);
      remote.pipe(client);
      client.pipe(remote);
    });
    ask.end();
  });
  await new Promise((resolve, reject) => { server.once("error", reject); server.listen(0, "127.0.0.1", resolve); });
  const { port } = server.address();
  for (const k of PROXY_VARS) env[k] = `http://127.0.0.1:${port}`;
  return port;
}
