// Delete every BirdEntity in the target env in batched transactions.
MATCH (e:BirdEntity {env: $env})
CALL (e) {
    DETACH DELETE e
} IN TRANSACTIONS OF 1000 ROWS
