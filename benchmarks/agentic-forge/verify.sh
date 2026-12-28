#!/usr/bin/env bash
# Dispatch to the per-case verifier; lives in $QSIEVE_TEST_DIR so the
# agent under test cannot edit its own grading logic.
python3 "$QSIEVE_TEST_DIR/verify_${QSIEVE_CASE_ID}.py"
