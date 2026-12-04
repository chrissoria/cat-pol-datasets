"""The model that writes the pipeline's labels, summaries and image descriptions.

Chris's decision of 2026-12-03: the Hugging Face inference key had been invalid since about 2026-04-01 (401), so
Truth Social labels, image descriptions, San Diego ordinance labels and bill summaries had stopped. They are written
from then on by Claude Sonnet 5.5 through the Claude subscription (cat-stack's `claude-agent` backend, no API key),
at low reasoning. Labels written before that came from a three-model Hugging Face ensemble; each row says which wrote
it (`cat_model` in trump-truth-social). Override with CATPOL_LABEL_MODEL / CATPOL_LABEL_SOURCE.
"""

import os

MODEL = os.getenv("CATPOL_LABEL_MODEL", "claude-sonnet-5-5")
SOURCE = os.getenv("CATPOL_LABEL_SOURCE", "claude-agent")
THINKING_BUDGET = int(os.getenv("CATPOL_LABEL_THINKING", "1024"))  # cat-stack maps <= 2048 tokens to effort "low"
WORKERS = int(os.getenv("CATPOL_LABEL_WORKERS", "4"))
IMAGES_PER_RUN = int(os.getenv("CATPOL_IMAGES_PER_RUN", "300"))  # images described each run, newest first; the rest wait
ORDINANCES_PER_RUN = int(os.getenv("CATPOL_ORDINANCES_PER_RUN", "500"))  # ordinances labelled a run, newest first
