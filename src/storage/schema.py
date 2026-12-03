"""SQLite DDL schema for MiniVoting v1 validator storage.

Enforces durable uniqueness and non-negative invariants required by
docs/module-interfaces.md §3 and docs/ke-hoach.md §10.1:
- UNIQUE(chain_id, height) and UNIQUE(chain_id, block_hash) on blocks
- PRIMARY KEY(chain_id, tx_id) on committed_transactions (at-most-once apply)
- CHECK(balance >= 0) and CHECK(nonce >= 0) on accounts
- PRIMARY KEY(chain_id, height, view) on height_locks and pending_proposals
- PRIMARY KEY(chain_id, height, view, phase) on own_votes and certificates
- PRIMARY KEY(chain_id, height, view, phase, sender_id) on received_votes
  and consensus_equivocations
"""

from __future__ import annotations

SCHEMA_VERSION = "1"

SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS node_metadata (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS blocks (
        chain_id TEXT NOT NULL,
        height INTEGER NOT NULL CHECK(height >= 0),
        block_hash TEXT NOT NULL,
        prev_hash TEXT NOT NULL,
        proposer_id TEXT,
        timestamp_ms INTEGER,
        tx_list_hash TEXT,
        state_hash TEXT NOT NULL,
        transaction_count INTEGER NOT NULL CHECK(transaction_count >= 0),
        proposal_json TEXT,
        block_json TEXT NOT NULL,
        certificate_json TEXT,
        created_at_ms INTEGER NOT NULL,
        PRIMARY KEY (chain_id, height),
        UNIQUE (chain_id, block_hash)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS committed_transactions (
        chain_id TEXT NOT NULL,
        tx_id TEXT NOT NULL,
        height INTEGER NOT NULL CHECK(height >= 1),
        block_hash TEXT NOT NULL,
        tx_index INTEGER NOT NULL CHECK(tx_index >= 0),
        tx_json TEXT NOT NULL,
        PRIMARY KEY (chain_id, tx_id),
        UNIQUE (chain_id, height, tx_index),
        FOREIGN KEY (chain_id, height) REFERENCES blocks(chain_id, height)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS accounts (
        chain_id TEXT NOT NULL,
        address TEXT NOT NULL,
        balance INTEGER NOT NULL CHECK(balance >= 0),
        nonce INTEGER NOT NULL CHECK(nonce >= 0),
        updated_at_height INTEGER NOT NULL CHECK(updated_at_height >= 0),
        PRIMARY KEY (chain_id, address)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS height_locks (
        chain_id TEXT NOT NULL,
        height INTEGER NOT NULL CHECK(height >= 1),
        view INTEGER NOT NULL CHECK(view = 0),
        block_hash TEXT NOT NULL,
        locked_at_ms INTEGER NOT NULL,
        PRIMARY KEY (chain_id, height, view)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS own_votes (
        chain_id TEXT NOT NULL,
        height INTEGER NOT NULL CHECK(height >= 1),
        view INTEGER NOT NULL CHECK(view = 0),
        phase TEXT NOT NULL CHECK(phase IN ('PREPARE', 'COMMIT')),
        block_hash TEXT NOT NULL,
        vote_json TEXT NOT NULL,
        created_at_ms INTEGER NOT NULL,
        PRIMARY KEY (chain_id, height, view, phase)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS pending_proposals (
        chain_id TEXT NOT NULL,
        height INTEGER NOT NULL CHECK(height >= 1),
        view INTEGER NOT NULL CHECK(view = 0),
        block_hash TEXT NOT NULL,
        proposal_json TEXT NOT NULL,
        saved_at_ms INTEGER NOT NULL,
        PRIMARY KEY (chain_id, height, view)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS certificates (
        chain_id TEXT NOT NULL,
        height INTEGER NOT NULL CHECK(height >= 1),
        view INTEGER NOT NULL CHECK(view = 0),
        phase TEXT NOT NULL CHECK(phase IN ('PREPARE', 'COMMIT')),
        block_hash TEXT NOT NULL,
        certificate_json TEXT NOT NULL,
        created_at_ms INTEGER NOT NULL,
        PRIMARY KEY (chain_id, height, view, phase)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS received_votes (
        chain_id TEXT NOT NULL,
        height INTEGER NOT NULL CHECK(height >= 1),
        view INTEGER NOT NULL CHECK(view = 0),
        phase TEXT NOT NULL CHECK(phase IN ('PREPARE', 'COMMIT')),
        sender_id TEXT NOT NULL,
        block_hash TEXT NOT NULL,
        vote_json TEXT NOT NULL,
        received_at_ms INTEGER NOT NULL,
        PRIMARY KEY (chain_id, height, view, phase, sender_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS consensus_equivocations (
        chain_id TEXT NOT NULL,
        height INTEGER NOT NULL CHECK(height >= 1),
        view INTEGER NOT NULL CHECK(view = 0),
        phase TEXT NOT NULL CHECK(phase IN ('PREPARE', 'COMMIT')),
        sender_id TEXT NOT NULL,
        vote_a_json TEXT NOT NULL,
        vote_b_json TEXT NOT NULL,
        detected_at_ms INTEGER NOT NULL,
        PRIMARY KEY (chain_id, height, view, phase, sender_id)
    )
    """,
)
