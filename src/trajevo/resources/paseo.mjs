// Official SDK bridge. JSONL only: no private daemon protocol or agent loop.
import { createInterface } from "node:readline";
const { createPaseoClient } = await import(process.env.PASEO_CLIENT_MODULE || "/usr/local/lib/node_modules/@getpaseo/client/dist/index.js");

const client = createPaseoClient({url: process.env.PASEO_URL || "ws://127.0.0.1:6767/ws", password: process.env.PASEO_PASSWORD});
await client.connect();
async function handle(message) {
  let agent;
  if (message.action === "create") {
    agent = await client.agents.create(message.options);
    return {id: agent.id};
  }
  agent = client.agents.ref(message.agent);
  if (message.action === "send") {
    await agent.send(message.prompt);
    return {sent: true};
  }
  if (message.action === "stop") {
    await agent.reload(); // documented SDK operation: interrupt, then reopen idle
  }
  await agent.refresh();
  const state = agent.current();
  let result;
  if (state?.status === "idle") result = await agent.waitForFinish(10);
  return {state, lastMessage: result?.lastMessage ?? null};
}
const input = createInterface({input: process.stdin, crlfDelay: Infinity});
input.on("line", line => {
  let message;
  try { message = JSON.parse(line); }
  catch { return; }
  handle(message).then(result => console.log(JSON.stringify({id: message.id, result})))
    .catch(error => console.log(JSON.stringify({id: message.id, error: String(error.message)})));
});
input.on("close", async () => { await client.close(); process.exit(0); });
