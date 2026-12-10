// Splitting deletes by kind in batched transactions avoids hanging on large graphs.
UNWIND $kinds AS kind
MATCH (e:BirdEntity {env: $env, kind: kind})
CALL (e) {
    DETACH DELETE e
} IN TRANSACTIONS OF 1000 ROWS
