CREATE CONSTRAINT bird_entity_id_kind_env IF NOT EXISTS
FOR (e:BirdEntity) REQUIRE (e.id, e.kind, e.env) IS UNIQUE
