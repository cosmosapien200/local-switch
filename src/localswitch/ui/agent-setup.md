Set up a local LLM for me, managed by Local Switch. Work through the steps below in order.

## What Local Switch is

Local Switch runs on this computer and starts one local LLM server at a time behind one address:
OpenAI-compatible at {{BASE}}/v1, Ollama-compatible at {{BASE}}, web page at {{BASE}}/ui/.
It does not include an inference engine or a model. Each **profile** is a launch command plus the address that command serves on.
Your job: get an engine and a model working here, then save a profile for it.

You need a shell on the computer that runs Local Switch. If you do not have one, tell me and stop.

## Rules

- Ask before every large download (say the size and where it goes), before anything with sudo, and before stopping a program.
- Do not change engines, models, scripts or profiles that already exist. Add new ones beside them.
- Check facts on the engine's or model's own page instead of relying on memory; versions, file names and options change often.
- Only bind model servers to 127.0.0.1, unless I ask for something else.

## 1. Look at the computer

Find out: distribution, GPU model and VRAM, driver, RAM (total and free), CPU, free disk space, engines already installed
(`llama-server`, Strata), GGUF or Strata model files already here, and what is using the GPU now.

## 2. Connect to Local Switch

Local Switch has an MCP server at {{BASE}}/mcp (streamable HTTP, no key).

- Claude Code: `claude mcp add --transport http --scope user local-switch {{BASE}}/mcp`
- OpenCode, merged into `opencode.json`: `{"mcp": {"servers": {"local-switch": {"type": "remote", "url": "{{BASE}}/mcp"}}}}`
- Other agents: add a remote HTTP MCP server with that address.

Tools: `list_profiles`, `get_profile`, `create_profile` (with `dry_run`), `update_profile`, `list_sessions`, `get_log_link`,
`get_settings`, `update_settings`. A new MCP server often only appears after you are restarted. You do not have to wait for that;
the same tools work with curl:

```bash
curl -s {{BASE}}/mcp -H 'content-type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"list_profiles","arguments":{}}}'
```

Call `list_profiles`, and `get_profile` on one if there are any, to follow the conventions already in use.

## 3. Ask me a few questions

Tell me briefly what you found, then ask these together, each with your recommendation. Skip what you already know.

1. What will I use it for: coding agent, chat, images, something else?
2. Which matters more: speed, answer quality, or room for a long context?
3. Which engine and model? Offer the two or three options that fit this computer, with download size and expected memory use.
4. Where should engines and models be stored, and how much disk space may they take?
5. How much RAM and VRAM must stay free for other programs?

Wait for my answers before you install or download anything.

## 4. Engine options

**llama.cpp**: the safe default. Runs GGUF models on NVIDIA, AMD, Intel or only the CPU.
- Source and ready-made builds: https://github.com/ggml-org/llama.cpp (also in Homebrew, Nix and conda-forge). Pick the build for
  this GPU: CUDA, ROCm, Vulkan or SYCL. The program you need is `llama-server`.
- Provider in Local Switch: `llama.cpp`.

**Strata**: made for large mixture-of-experts models that do not fit in VRAM. It keeps part of the model in RAM. Often faster for those,
but it supports only certain models and graphics cards.
- Source: https://github.com/Niko1221/Strata. Read its `docs/AI_SETUP.md`, `docs/MODELS.md` and `docs/INSTALL.md` first.
- `strata launch --plan` shows whether a model fits, without changing anything.
- `strata launch` leaves the server running in the background, where Local Switch cannot stop it, so do not use it as a profile's command. Use
  the foreground server from `docs/LLAMA_SWAP.md` instead: `exec .../python terminal/serve/server.py --engine strata --config ... --port ...`,
  after `./setup.sh --no-start`. If the chosen model cannot be served that way, tell me and suggest llama.cpp.
- Provider in Local Switch: `strata`.

Any other server with an OpenAI-compatible API may work under provider `llama.cpp`, if it has a page that answers 200 only once the
model is ready; put that in the profile's `health` field. Tell me that this is less tested.

## 5. Models

Models come from https://huggingface.co. Prefer the model's own maker or well-known converters such as `unsloth`, `ggml-org` and `bartowski`.

A good first candidate is **Qwen4-35B-A3B**, a mixture-of-experts model that handles tools and images:
- llama.cpp: https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF. The `UD-Q4_K_XL` version is two files, about 36 GB. Smaller versions are there too.
- Strata 0.2.26 or newer: https://huggingface.co/strata-engine/Qwen4-35B-A3B-Strata. Compact (11.5 GB, for 12 GB cards), Balanced (22.6 GB, 24 GB)
  or Ultra (28.1 GB, 32 GB), plus a lookup table of at least 11.5 GB that every pack needs.

If it does not fit, look for a smaller current model and say what I give up. Leave several GB of RAM for the system, and count the context's
memory too, not only the model file. For images, llama.cpp also needs the model's `mmproj` file (`--mmproj`). Check downloads against the
published size or checksum.

## 6. Write the start script

Write one executable script per profile, starting with `#!/usr/bin/env bash`. Local Switch runs it and later stops it, so:

- The server must stay in the **foreground**. End with `exec <server> ...`; no `&`, `nohup`, `systemctl` or `docker run -d`.
- Use absolute paths, bind to 127.0.0.1, and pick a free port. Not Local Switch's own. All profiles can share one port, because only one runs at a time.
- Set the context length explicitly.

Example for llama.cpp:

```bash
#!/usr/bin/env bash
exec /path/to/llama-server -m /path/to/model.gguf --host 127.0.0.1 --port 8189 -c 65536 -ngl 99 --jinja
```

For a mixture-of-experts model that is larger than the VRAM, look at `--cpu-moe` and `--n-cpu-moe` in `llama-server --help`.

## 7. Create the profile

Call `create_profile` with `dry_run: true`, fix what it reports, then call it again without `dry_run`. Fields:

- `id`: the model name clients use; lowercase letters, digits and dashes, such as `qwen4-llama-64k`
- `name`, `provider` (`llama.cpp` or `strata`)
- `command`: the script's absolute path
- `endpoint`: `http://127.0.0.1:8189/v1`, matching the script's port
- `context`: the same number as in the script
- `tools`, `vision`: whether the model supports them
- `load_timeout_s`: default 600; raise it for slow disks

## 8. Test it

Loading a profile stops the model that is running now. If one is running, ask me first. Then:

```bash
curl -s {{BASE}}/v1/chat/completions -H 'content-type: application/json' \
  -d '{"model":"PROFILE_ID","messages":[{"role":"user","content":"Say hello."}],"max_tokens":200}'
```

The first request loads the model, so it can take minutes. If it fails, read the engine's log: `list_sessions`, then `get_log_link`.
Usual causes: not enough VRAM or RAM (lower the context or keep more of the model in RAM), a wrong path, or a port already in use.
Send a second request and note the speed; the web page shows it as well.

## 9. Finish

Tell me: the profile's id, where the engine, model and script are, memory use and speed as measured, what you could not check, and how to connect
my apps ({{BASE}}/v1, any API key, model = profile id). Offer one or two useful extra profiles, such as a longer context, but do not create them unasked.
