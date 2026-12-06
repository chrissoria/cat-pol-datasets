#!/usr/bin/env python3
"""Classify Truth Social posts using the existing ensemble workflow."""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pandas as pd

# Posts labelled a run, newest first, and the chunk size. The step had no cap and no stop: on 2026-12-04, with the
# subscription's 5-hour limit used up, it asked for all 3,966 waiting posts one by one, every call refused, and the
# run took 7.5 h (audit 2026-12-05). Now it is CLASSIFY_PER_RUN a run (lib/labeler.py may set it;
# CATPOL_CLASSIFY_PER_RUN overrides), in chunks of CLASSIFY_CHUNK, stopping at the first chunk with no post labelled.
CLASSIFY_PER_RUN = int(os.getenv("CATPOL_CLASSIFY_PER_RUN", "500"))
CLASSIFY_CHUNK = 25

CAT_COLS = [
    "cat_attacking_individual",
    "cat_attacking_opposition",
    "cat_threatening_intl",
    "cat_enacting_aggressive",
    "cat_enacting_nonaggressive",
    "cat_deescalating",
    "cat_praising_endorsing",
    "cat_self_promotion",
    "cat_other",
]

CAT_NAMES = [
    "Attacking individual — targeting a specific person by name",
    "Attacking political opposition — targeting Democrats, a party, or political group broadly",
    "Threatening/escalating internationally — conditional threats, tariff warnings, military posturing",
    "Enacting aggressive policy — imposing tariffs, sanctions, bans, military action (already done)",
    "Enacting non-aggressive policy — signing bills, executive orders, domestic programs, appointments",
    "De-escalating conflict — toning down, announcing deals, peace talks, ceasefire",
    "Praising/endorsing — positive statements about a person, leader, ally",
    "Self-promotion — boasting about achievements, economy, polls, ratings",
    "Other — does not fit any above category",
]

CAT_SYSTEM_PROMPT = (
    'Classification guidance per category:\n\n'
    '- Attacking individual — targeting a specific person by name: Assign "Attacking individual" when a text explicitly criticizes or attacks a specific person by name, and not when it simply mentions or praises them, or shares a link discussing them without commentary. Do not assign this category to texts that broadly target a party, group, or ideology unless they specifically name and attack an individual.\n'
    '- Attacking political opposition: Assign this category when a text explicitly criticizes or attacks Democrats, a party, or a political group broadly, and not just a specific individual. Do not assign this category when a text is just sharing a link or when the criticism is directed at a specific person rather than a broader group or party.\n'
    '- Enacting aggressive policy: Assign when the text explicitly describes or reports a specific aggressive action that has been taken, such as imposing tariffs, enforcing sanctions, implementing bans, or conducting military operations. Do not assign to URLs or links alone.\n'
    '- Enacting non-aggressive policy: Assign when the text explicitly mentions the implementation of a domestic policy, program, or appointment through actions like signing bills or executive orders, and does not involve aggressive actions.\n'
    '- Praising/endorsing: Assign when a text contains explicit positive statements or endorsements about a specific person, leader, or ally. Do not assign when a text merely reports on someone\'s actions or shares a link without expressing clear positive sentiment.\n'
    '- URL/link only: Do not assign — filter these to Other instead.\n'
)


def classify_truthsocial_posts(
    updated: pd.DataFrame,
    log: logging.Logger,
    checkpoint_dir: Path,
    hf_api_key: str | None,
    tag: str = "[TruthSocial]",
) -> pd.DataFrame:
    """Apply ensemble category labels to new Truth Social text posts."""
    updated = updated.copy()

    try:
        import cat_pol as pol
        from lib import labeler

        if True:  # the labeler runs on the Claude subscription (lib/labeler.py); no keys are needed
            for col in CAT_COLS:
                if col not in updated.columns:
                    updated[col] = pd.NA

            needs_classify = updated[
                (updated["text"].fillna("").str.strip().str.len() > 20)
                & (updated["cat_other"].isna())
                & (pd.to_datetime(updated["datetime"], errors="coerce", utc=True)
                   >= pd.Timestamp("2024-11-05", tz="UTC"))
            ]
            cap = getattr(labeler, "CLASSIFY_PER_RUN", CLASSIFY_PER_RUN)
            if len(needs_classify) > cap:
                log.info(f"{tag} {len(needs_classify)} posts wait; classifying the newest {cap} this run")
                needs_classify = needs_classify.assign(
                    _when=pd.to_datetime(needs_classify["datetime"], errors="coerce", utc=True)) \
                    .sort_values("_when", ascending=False).head(cap).drop(columns="_when")
            if len(needs_classify) > 0:
                log.info(f"{tag} Classifying {len(needs_classify)} new text posts ({labeler.MODEL} via {labeler.SOURCE})...")
                if "cat_model" not in updated.columns:
                    updated["cat_model"] = pd.NA
                classified = 0
                for chunk_start in range(0, len(needs_classify), CLASSIFY_CHUNK):
                    chunk = needs_classify.iloc[chunk_start:chunk_start + CLASSIFY_CHUNK]
                    try:
                        result = pol.classify(
                            input_data=chunk["text"].tolist(),
                            categories=CAT_NAMES,
                            document_context="Trump Truth Social posts",
                            system_prompt=CAT_SYSTEM_PROMPT,
                            models=[(labeler.MODEL, labeler.SOURCE, None, {"creativity": 0})],
                            max_workers=labeler.WORKERS,
                            add_other=False,
                            check_verbosity=False,
                            safety=True,
                            filename="truthsocial_classify_checkpoint",
                            save_directory=str(checkpoint_dir),
                            thinking_budget=labeler.THINKING_BUDGET,
                        )
                    except Exception as e:
                        log.warning(f"{tag} Classification failed: {e}; the rest wait for the next run")
                        break
                    # One model gives `category_N`; an ensemble gives `..._consensus`. Only a row that succeeded is
                    # labelled, and only a row still unlabelled is asked, so a label is never overwritten and a
                    # failed row is asked again on the next run.
                    label_cols = [c for c in result.columns if "consensus" in c] or \
                        [c for c in result.columns if c.startswith("category_")]
                    done = 0
                    for i, (orig_idx, _) in enumerate(chunk.iterrows()):
                        if i < len(result) and result.iloc[i].get("processing_status") == "success":
                            for cat_col, label_col in zip(CAT_COLS, label_cols):
                                updated.at[orig_idx, cat_col] = result.iloc[i].get(label_col, 0)
                            updated.at[orig_idx, "cat_model"] = labeler.MODEL
                            done += 1
                    classified += done
                    if done == 0:
                        # Every post in the chunk refused: a usage limit or an outage, not bad posts. Asking the
                        # rest would only spend the window the cloud routines share.
                        log.warning(f"{tag} No post in a chunk of {len(chunk)} was classified; stopping, "
                                    f"{len(needs_classify) - chunk_start - len(chunk)} wait for the next run")
                        break
                log.info(f"{tag} Classified {classified}/{len(needs_classify)} posts")
            else:
                log.info(f"{tag} No new posts to classify")
        else:
            pass
    except Exception as e:
        log.warning(f"{tag} Could not classify posts: {e}")

    return updated
