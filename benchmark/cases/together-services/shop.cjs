// Sells seats and charges a bank for each sale. What is left lives in memory.
"use strict";
const http = require("node:http");
let left = 0;
let latest = 0;

const send = (response, status, value) => {
  const body = JSON.stringify(value);
  response.writeHead(status, { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(body) }).end(body);
};

async function charge(seats) {
  const reply = await fetch(process.env.BANK_URL + "/charge", { method: "POST", body: JSON.stringify({ seats }) });
  return (await reply.json()).receipt;
}

async function buy(seats) {
  if (seats > left) return 409;
  left -= seats;
  const receipt = await charge(seats);
  latest = Math.max(latest, receipt);
  return 200;
}

const server = http.createServer(async (request, response) => {
  if (request.method === "GET") return send(response, 200, { left, latest });
  let text = "";
  for await (const part of request) text += part;
  const seats = JSON.parse(text);
  if (request.url === "/open") {
    [left, latest] = [seats, 0];
    return send(response, 200, {});
  }
  send(response, await buy(seats), {});
});
server.listen(0, "127.0.0.1", () => console.log(`http://127.0.0.1:${server.address().port}`));
