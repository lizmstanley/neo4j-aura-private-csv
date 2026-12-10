LOAD CSV WITH HEADERS FROM $csv_url AS row
CALL (row) {
    MERGE (e:BirdEntity:$(row.kind) {id: row.id, kind: row.kind, env: $env})
    SET e.name = row.name
} IN TRANSACTIONS OF 1000 ROWS
