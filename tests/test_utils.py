"""Tests unitaires sur les fonctions pures de server.py (aucune dépendance réseau)."""

import server


def test_sanitize_name_basic():
    assert server._sanitize_name("Mon Projet!") == "MonProjet"


def test_sanitize_name_strips_edges_and_truncates():
    assert server._sanitize_name("..--app--..") == "app"
    assert len(server._sanitize_name("a" * 100)) == 48


def test_sanitize_name_empty_falls_back():
    assert server._sanitize_name("") == "app"
    assert server._sanitize_name("!!!") == "app"


def test_clean_output_strips_normalization_notice():
    raw = "Normalized model 'x' -> 'y'\nsecond line of notice\nreal answer\n"
    assert server._clean_output(raw) == "real answer"


def test_clean_output_passthrough():
    assert server._clean_output("hello\nworld") == "hello\nworld"
