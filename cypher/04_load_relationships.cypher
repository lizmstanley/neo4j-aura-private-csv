LOAD CSV WITH HEADERS FROM $csv_url AS row
WITH row
WHERE toInteger(row.confidence) >= $min_confidence
  AND toUpper(row.relationship) IN $allowed_relationships
CALL (row) {
    MATCH (a:BirdEntity {id: row.from_id, kind: row.from_kind, env: $env})
    MATCH (b:BirdEntity {id: row.to_id, kind: row.to_kind, env: $env})
    MERGE (a)-[r:$(toUpper(row.relationship)) {
        source: row.source,
        env: $env
    }]->(b)
    ON CREATE SET r.created_at = timestamp()
    SET r.confidence = toInteger(row.confidence),
        r.note = CASE
            WHEN row.note IS NOT NULL AND NOT isEmpty(trim(row.note))
            THEN trim(row.note)
            ELSE null
        END
} IN TRANSACTIONS OF 1000 ROWS
