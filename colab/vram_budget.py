"""Estimate a single-GPU GGUF budget from explicit model dimensions."""


def calculate_vram_budget(
    total_vram_mib: int,
    weights_mib: int,
    ctx_len: int = 8192,
    *,
    layers: int = 32,
    kv_heads: int = 8,
    head_dim: int = 128,
) -> dict:
    if type(weights_mib) is not int or weights_mib < 0:
        raise ValueError("weights_mib must be a nonnegative integer")
    for value in (total_vram_mib, ctx_len, layers, kv_heads, head_dim):
        if type(value) is not int or value <= 0:
            raise ValueError(
                "GPU size, context length and model dimensions must be positive integers"
            )

    usable = total_vram_mib * 97 // 100
    driver, fixed = 1024, 512
    overhead = weights_mib * 5 // 100
    available = usable - driver - fixed - weights_mib - overhead
    entries = 2 * ctx_len * layers * kv_heads * head_dim  # keys and values
    mib = 2**20
    f16 = (entries * 2 + mib - 1) // mib
    # A q8_0 block holds 32 int8 values and one f16 scale.
    blocks = (entries + 31) // 32
    q8 = (blocks * 34 + mib - 1) // mib
    dtype, cache = ("f16", f16) if f16 <= available else ("q8_0", q8)
    return {
        "total_mib": total_vram_mib,
        "usable_mib": usable,
        "driver_mib": driver,
        "fixed_mib": fixed,
        "weights_mib": weights_mib,
        "weight_overhead_mib": overhead,
        "kv_cache_mib": cache,
        "headroom_mib": available - cache,
        "kv_dtype": dtype,
        "fits": cache <= available,
    }
