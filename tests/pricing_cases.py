"""USD per million tokens in input, cached input, cache write and output order.

Extracted from openai-pricing.snapshot.json and gpt-6-astra.snapshot.json in
https://github.com/ellery97/codex-usage/tree/ec2fffa032b2b041637f8c9aac36e52f98540bc5/pricing
Each case includes both standard and long-context rates.
"""

GPT_56_RATES = (
    ("gpt-5.6-sol", "2026-07-09T00:00:00+00:00", (5, 0.5, 6.25, 30), (10, 1, 12.5, 45)),
    ("gpt-5.6-terra", "2026-07-09T00:00:00+00:00", (2.5, 0.25, 3.125, 15), (5, 0.5, 6.25, 22.5)),
    ("gpt-5.6-terra", "2026-07-30T00:00:00+00:00", (2, 0.2, 2.5, 12), (4, 0.4, 5, 18)),
    ("gpt-5.6-luna", "2026-07-09T00:00:00+00:00", (1, 0.1, 1.25, 6), (2, 0.2, 2.5, 9)),
    ("gpt-5.6-luna", "2026-07-30T00:00:00+00:00", (0.2, 0.02, 0.25, 1.2), (0.4, 0.04, 0.5, 1.8)),
)

GPT_6_RATES = (
    ("gpt-6-astra", (10, 1, 12.5, 50), (20, 2, 25, 75)),
    ("gpt-6-luna", (0.1, 0.01, 0.125, 0.5), (0.2, 0.02, 0.25, 0.75)),
    ("gpt-6-sol", (2, 0.2, 2.5, 10), (4, 0.4, 5, 15)),
    ("gpt-6.1-sol", (2, 0.1, 2.5, 10), (4, 0.2, 5, 15)),
    ("gpt-6.1-terra", (1, 0.05, 1.25, 5), (2, 0.1, 2.5, 7.5)),
    ("gpt-6.2-astra", (8, 0.4, 10, 40), (16, 0.8, 20, 60)),
    ("gpt-6.2-sol", (2, 0.1, 2.5, 10), (4, 0.2, 5, 15)),
    ("gpt-6.3-astra", (8, 0.4, 10, 40), (16, 0.8, 20, 60)),
)
