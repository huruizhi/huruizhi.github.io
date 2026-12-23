"""Trace OpenBMB's duplex wrapper on tiny random Qwen3, no model weights.
Python 3.13, torch 2.8.0, transformers 4.51.0, numpy 2.3.5.
Only the Python sources named in HASH are fetched (or use --source DIR).
"""
import argparse, ast, hashlib, json, logging, sys, time, threading, types, urllib.request
from pathlib import Path
from typing import Optional, Union, List
from types import SimpleNamespace as NS

import numpy as np
import torch
import transformers
from transformers import Qwen3Config, Qwen3ForCausalLM

REV = "fb09628e98b1f55d8d5b863e0eccfcdd11bff499"
HASH = {"utils.py": "0372698343830d4a96524f56a91a8cabf628fd7c57dde8b25db43eed1f6042c1",
        "modeling_minicpmo.py": "25359f891d1aa81de16b51a24a97b8c8262b83ce3920c36b92be441fde8e4282"}

def load_wrapper(directory):
    # Run only the pinned utility module and the duplex class. No remote model initialization.
    src = {}
    for name, sha in HASH.items():
        raw = ((Path(directory)/name).read_bytes() if directory else
               urllib.request.urlopen(f"https://huggingface.co/openbmb/MiniCPM-o-4_5/resolve/{REV}/{name}", timeout=60).read())
        if hashlib.sha256(raw).hexdigest() != sha:
            raise ValueError("Source revision mismatch: " + name)
        src[name] = raw
    mod = types.ModuleType("mcpm_trace.utils")
    sys.modules[mod.__name__] = mod
    exec(compile(src["utils.py"], "utils.py", "exec"), mod.__dict__)
    tree = ast.parse(src["modeling_minicpmo.py"])
    tree.body = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "MiniCPMODuplex"]
    env = dict(globals(), DuplexWindowConfig=mod.DuplexWindowConfig, __package__="mcpm_trace", logger=logging.getLogger("trace"))
    exec(compile(tree, "modeling_minicpmo.py", "exec"), env)
    return env["MiniCPMODuplex"]

class Tokenizer:
    eos_token_id = 0
    unk_token_id = None
    def __init__(self):
        self.ids = {}
    def convert_tokens_to_ids(self, s):
        return self.ids.setdefault(s, len(self.ids)+1)
    def decode(self, ids, **kwargs):
        return str(list(ids))

class Features(NS):
    def to(self, device):
        return self

class SyntheticInputs(torch.nn.Module):
    """Replace perception and speech synthesis, keep the real LLM forward / KV path."""
    def __init__(self, llm):
        super().__init__()
        self.llm, self.config = llm, NS()
        self.processor = NS(tokenizer=Tokenizer(), process_image=lambda *a, **k: Features(),
            process_audio_streaming=lambda *a, **k: Features(audio_features=np.zeros((1,80,100))),
            get_streaming_chunk_size=lambda: 16000,
            _streaming_mel_processor=NS(get_config=lambda: {"effective_first_chunk_ms":1035}))
    def init_tts(self, **kwargs):
        pass
    def get_vision_embedding(self, data):
        return [self.visual.unsqueeze(0)]
    def get_audio_embedding_streaming(self, *args, **kwargs):
        return [[self.audio]]

@torch.no_grad()
def run(Wrapper, llm, data, device, batched=False, change=None):
    m = SyntheticInputs(llm)
    d = Wrapper.from_existing_model(m, device=device, generate_audio=False)
    tokenizer = m.processor.tokenizer
    trace, prefix, saved, ready, sampled = [], [], [], [], []
    def hook(model, args, kwargs, out):
        x = kwargs["inputs_embeds"]
        n, length = sum(t.shape[1] for t in prefix), x.shape[1]
        pos = kwargs["position_ids"][0].tolist()
        assert pos == list(range(n, n + length))
        prefix.append(x.clone())
        cache = out.past_key_values
        assert x.device.type == device
        for k, v in zip(cache.key_cache, cache.value_cache):
            assert k.shape == v.shape == (1, 2, n + length, 16)
        trace.append(dict(unit=unit, phase=phase, start=n, end_inclusive=n+length-1,
                          count=length, kv_after=n+length, device=str(x.device)))
    # Eager attention exposes real weights. Check the exact causal frontier on every row.
    visibility = []
    def attention_hook(model, args, kwargs, output):
        weights = output[1]
        q, k = weights.shape[-2:]
        nz = (weights[0,0].cpu() > 0)
        expected = torch.arange(k)[None,:] <= torch.arange(k-q,k)[:,None]
        assert torch.equal(nz, expected)
        visibility.append(dict(weight_shape=list(weights.shape), first_query_last_visible=k-q,
                               last_query_last_visible=k-1))
    attn = llm.model.layers[0].self_attn.register_forward_hook(attention_hook, with_kwargs=True)
    handle = llm.register_forward_hook(hook, with_kwargs=True)
    # Script only the sampler to fix branch paths; logits are always computed by Qwen3.
    plans = [[d.speak_token_id, 40, 41, d.chunk_eos_token_id],
             [d.speak_token_id, 42, d.turn_eos_token_id, d.chunk_eos_token_id],
             [d.listen_token_id]]
    def control(logits, **kwargs):
        if not sampled:
            assert torch.equal(logits, ready[-1])
        token = plans[unit-1][len(sampled)]
        sampled.append(token)
        return torch.tensor([token], device=device)
    d.decoder.decode = control
    errors, states = [], []
    try:
        for unit, (vis, aud) in enumerate(data, 1):
            phase, sampled = "prefill", []
            m.visual = -vis if unit == 2 and change == "vision" else vis
            m.audio = -aud if unit == 2 and change == "audio" else aud
            result = d.streaming_prefill(np.zeros(16000, dtype=np.float32), [object()],
                                         batch_vision_feed=batched)
            assert result["success"], result
            ready.append(d.pending_logits.clone())
            if unit == 2:
                for a, b in zip(saved, d.decoder.cache.key_cache + d.decoder.cache.value_cache):
                    assert torch.equal(a, b[:, :, :a.size(2), :]), "old K/V altered"
            phase = "generate"
            output = d.streaming_generate()
            assert sampled == plans[unit-1] and d.pending_logits is None
            assert output["is_listen"] == (unit == 3)
            assert d.current_turn_ended == (unit != 1)
            states.append(dict(unit=unit, sampled_ids=sampled, is_listen=output["is_listen"],
                               turn_closed=d.current_turn_ended, kv_after=d.decoder.get_cache_length()))
            if unit == 1:
                saved = [x.clone() for x in d.decoder.cache.key_cache + d.decoder.cache.value_cache]
    finally:
        handle.remove()
        attn.remove()
    assert len(visibility) == len(trace)
    for row, visible in zip(trace, visibility):
        row['attention_layer0'] = visible
    # Independent single-pass causal baseline for the very same concatenated embeddings.
    seq = torch.cat(prefix, dim=1)
    full = llm(inputs_embeds=seq, use_cache=False).logits
    for i, logits in enumerate(ready, 1):
        end = max(r["end_inclusive"] for r in trace if r["unit"] == i and r["phase"] == "prefill")
        errors.append((logits-full[:, end]).abs().max().item())
    assert max(errors) < 2e-5
    assert [s["kv_after"] for s in states] == [82,164,243]
    return torch.cat(ready), dict(trace=trace, states=states, full_pass_max_errors=errors,
                                  unchanged_first_unit_kv=True, first_sample_uses_pending_logits=True,
                                  control_ids=tokenizer.ids)

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--source", help="directory with the two pinned .py files")
    p.add_argument("--device", choices=["cpu","mps","cuda"], default="cpu")
    a = p.parse_args()
    torch.manual_seed(45)
    torch.set_num_threads(1)
    wrapper = load_wrapper(a.source)
    config = Qwen3Config(vocab_size=128, hidden_size=64, intermediate_size=128, num_hidden_layers=2,
                         num_attention_heads=4, num_key_value_heads=2, head_dim=16,
                         use_cache=True, sliding_window=None, attn_implementation="eager")
    llm = Qwen3ForCausalLM(config).eval().to(a.device)
    frames = [(torch.randn(64,64).to(a.device), torch.randn(10,64).to(a.device)) for _ in range(3)]
    def probe(**kw):
        return run(wrapper,llm,frames,a.device,**kw)
    ref, report = probe()
    other, batched = probe(batched=True)
    diff = (ref-other).abs().max().item()
    assert diff < 2e-5
    changes = {}
    for field in ["vision","audio"]:
        scores, _ = probe(change=field)
        delta = (ref-scores).abs().amax(dim=-1).tolist()
        assert delta[0] == 0 and delta[1] > 1e-5 and delta[2] > 1e-5
        changes[field] = delta
    print(json.dumps(dict(hf_revision=REV, python=sys.version.split()[0], torch=torch.__version__,
          transformers=transformers.__version__, device=a.device, seed=45,
          scope="Random tiny Qwen3, synthetic modality embeddings, scripted token choices. No TTS or real model weights.",
          changed_unit2_max_abs_delta_by_unit=changes, batched_vision_max_abs_diff=diff,
          batched_first_prefill=[r["count"] for r in batched["trace"] if r["phase"]=="prefill" and r["unit"]==1],
          **report), indent=2))

if __name__ == "__main__":
    main()
