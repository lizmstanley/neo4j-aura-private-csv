LOAD CSV WITH HEADERS FROM $csv_url AS row
WITH row
WHERE toInteger(row.confidence) >= $min_confidence
CALL (row) {
    MATCH (a:BirdEntity {id: row.from_id, kind: row.from_kind, env: $env})
    MATCH (b:BirdEntity {id: row.to_id, kind: row.to_kind, env: $env})
    MERGE (a)-[r:$(toUpper(row.relationship)) {
        source: row.source,
        confidence: toInteger(row.confidence),
        env: $env
    }]->(b)
    ON CREATE SET r.created_at = timestamp()
    FOREACH (_ IN CASE WHEN row.note IS NOT NULL AND NOT isEmpty(trim(row.note)) THEN [1] ELSE [] END |
        SET r.note = trim(row.note)
    )
} IN TRANSACTIONS OF 1000 ROWS
