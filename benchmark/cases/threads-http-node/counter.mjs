// A counter behind an await. Another request comes in there, and node closes a connection that was idle for five seconds.
import { createServer } from "node:http";

let count = 0;
const pause = () => new Promise(setImmediate);

async function add() {
  await pause();
  const before = count;
  count = before + 1; // Nothing comes between the two.
  return count;
}

const server = createServer(async (request, response) => {
  request.resume();
  let value = null;
  if (request.url === "/add") value = await add();
  else if (request.url === "/open") count = 0;
  else value = count;
  const body = JSON.stringify(value);
  response.writeHead(200, { "Content-Length": body.length });
  response.end(body);
});
process.on("SIGTERM", () => process.exit(0));
server.listen(0, "127.0.0.1", () => console.log(`http://127.0.0.1:${server.address().port}`));
