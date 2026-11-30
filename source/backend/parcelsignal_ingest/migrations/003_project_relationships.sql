CREATE TABLE IF NOT EXISTS project_relationships (
 project_id text NOT NULL REFERENCES projects(project_id),
 entity_type text NOT NULL CHECK(entity_type IN ('parcel','civic','assessment','building')),
 entity_key text NOT NULL, method text NOT NULL,
 confidence text NOT NULL CHECK(confidence IN ('published','exact','candidate','unresolved')),
 evidence jsonb NOT NULL, observation_id bigint NOT NULL REFERENCES project_observations(observation_id),
 recorded_at timestamptz NOT NULL,
 PRIMARY KEY(project_id,entity_type,entity_key,method)
);
CREATE INDEX IF NOT EXISTS project_relationship_lookup ON project_relationships(entity_type,entity_key,confidence);
CREATE TABLE IF NOT EXISTS project_link_runs (
 run_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 completed_at timestamptz NOT NULL, projects_with_pid bigint NOT NULL,
 projects_with_assessment bigint NOT NULL, unresolved_projects bigint NOT NULL,
 assessment_build text
);
