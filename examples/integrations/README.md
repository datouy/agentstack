# Framework and sandbox adapters

These examples use the normal HTTP boundary. No framework-specific hook is
required: set the SDK/provider base URL, then let replaykit record or replay
the requests.

## OpenAI Agents SDK

```bash
python -m pip install openai-agents
replaykit capture --out .agentstack/cassettes/agents.json \
  -- python examples/integrations/openai_agents_sdk.py
replaykit run --cassette .agentstack/cassettes/agents.json \
  -- python examples/integrations/openai_agents_sdk.py
```

The Agents SDK reads `OPENAI_BASE_URL`; replaykit sets it for the child process.

## LangGraph

```bash
python -m pip install langgraph langchain-openai
replaykit capture --out .agentstack/cassettes/langgraph.json \
  -- python examples/integrations/langgraph_agent.py
replaykit gate --cassette .agentstack/cassettes/langgraph.json \
  --assertions replaykit.assertions.json \
  -- python examples/integrations/langgraph_agent.py
```

LangGraph is an orchestration layer; `ChatOpenAI` still makes the same
OpenAI-compatible HTTP request, so the graph topology itself is not serialized
into the cassette. Keep topology assertions in your normal test suite.

## Agent transcript context

When your IDE or coding agent can export a JSONL transcript understood by
`ctx trace`, attach it to the context stage:

```bash
agentstack run \
  --context-transcript traces/agent-run.jsonl \
  --cassette .agentstack/cassettes/task.json \
  -- python agent.py
```

Without a transcript, the context stage reports declared repository sources and
their lint findings. It does not claim that the agent loaded those sources.
`ctx explain` remains a simulation of a common loader policy.

## Docker replay boundary

On a machine with Docker, `examples/sandbox/run-replay-in-docker.sh` runs the
replay-only path in a container with `--network none`. The source and cassette
are mounted read-only; replaykit copies the source into a writable evidence
directory.

```bash
examples/sandbox/run-replay-in-docker.sh \
  your-agent-image:latest ./workspace ./cassette.json ./evidence \
  -- python agent.py
```

The image must already contain the agent's dependencies. This wrapper does not
provide a kernel sandbox for a live observation run, and it cannot make an image
Docker offers run on a host without Docker.
