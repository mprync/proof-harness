// One editor of one payment. It saves only over the version that it shows.
const path = location.pathname.replace(/\/edit$/, '')
const [input, button] = document.querySelector('form').elements
const saved = document.querySelector('#saved')
const notice = document.querySelector('[role=status]')
let version

async function show () {
  const reply = await fetch(path)
  version = reply.headers.get('ETag')
  saved.textContent = (await reply.json()).amount
}

document.querySelector('form').addEventListener('submit', async event => {
  event.preventDefault()
  button.disabled = true
  const reply = await fetch(path, {
    method: 'PUT',
    headers: { 'If-Match': version, 'Content-Type': 'application/json' },
    body: JSON.stringify({ amount: input.valueAsNumber })
  })
  await show()
  notice.textContent = { 200: 'Saved', 412: 'Conflict' }[reply.status] ?? 'Not saved'
  button.disabled = false
})

await show()
