"""Fine-tune data for Hex CLI (TODO item 16).

Tasks are evals.runner.Case objects. A teacher model stands in for the NPU
model behind the production run_autopilot, and every model call of a run that
passes its check becomes one training example: the exact messages Hex sent,
and the reply. Nothing here changes what the shipped agent does.
"""
