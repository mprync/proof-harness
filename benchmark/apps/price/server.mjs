import { createServer } from 'node:http'

const server = createServer((request, reply) => {
  const subtotal = Number(request.url.split('/').at(-1))
  reply.end(JSON.stringify(subtotal + 7))
})
server.listen(0, '127.0.0.1', () => console.log(`Listening on: http://127.0.0.1:${server.address().port}`))
