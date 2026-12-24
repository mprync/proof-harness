// Standalone local HTTP application. Supply a SQLite file with a payments table.
import { readFileSync } from 'node:fs'
import { createServer } from 'node:http'
import { DatabaseSync } from 'node:sqlite'

const db = new DatabaseSync(process.argv[2])
const find = db.prepare('SELECT amount, version FROM payments WHERE id=?')
const update = db.prepare('UPDATE payments SET amount=?, version=version+1 WHERE id=? AND version=?')

const page = (reply, name, type) =>
  reply.writeHead(200, { 'Content-Type': type }).end(readFileSync(new URL(name, import.meta.url)))

const server = createServer(async (request, reply) => {
  if (/^\/payments\/\d+\/edit$/.test(request.url)) return page(reply, 'form.html', 'text/html')
  if (request.url === '/form.js') return page(reply, 'form.js', 'text/javascript')
  const path = /^\/payments\/(\d+)$/.exec(request.url)
  if (!path) return reply.writeHead(404).end()
  const id = Number(path[1])
  if (request.method === 'GET') {
    const row = find.get(id)
    if (!row) return reply.writeHead(404).end()
    reply.writeHead(200, { 'Content-Type': 'application/json', ETag: JSON.stringify(String(row.version)) })
    return reply.end(JSON.stringify({ amount: row.amount }))
  }
  if (request.method !== 'PUT') return reply.writeHead(405).end()
  const tag = /^"(\d+)"$/.exec(request.headers['if-match'])
  if (!tag) return reply.writeHead(428).end()
  try {
    let body = ''
    request.setEncoding('utf8')
    for await (const part of request) {
      body += part
      if (body.length > 4096) return reply.writeHead(413).end()
    }
    const { amount } = JSON.parse(body)
    if (!Number.isSafeInteger(amount) || amount < 0) return reply.writeHead(400).end()
    const { changes } = update.run(amount, id, Number(tag[1]))
    reply.writeHead(changes ? 200 : 412).end()
  } catch (error) {
    reply.writeHead(error instanceof SyntaxError ? 400 : 500).end()
  }
})

server.listen(0, '127.0.0.1', () => console.log('http://127.0.0.1:' + server.address().port))
process.once('SIGTERM', () => server.close(() => db.close()))
