"""Tests never call outside services: live exchange rates are off unless a test turns them on with a mock."""
import os

os.environ["MARKET_FX_SOURCE"] = "off"
