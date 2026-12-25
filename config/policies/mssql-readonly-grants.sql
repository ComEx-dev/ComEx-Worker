-- Reference only; never executed automatically by ComEx-Worker.
-- Replace names with approved ComEx objects and run through the DBA change process.
-- The worker application-level policy is not a substitute for database grants.

-- CREATE LOGIN comex_worker_ro WITH PASSWORD = '<from approved secret store>';
-- CREATE USER comex_worker_ro FOR LOGIN comex_worker_ro;

-- GRANT SELECT ON OBJECT::sales.MonthlyTerritorySales TO comex_worker_ro;
-- GRANT SELECT ON OBJECT::sales.Orders TO comex_worker_ro;
-- GRANT SELECT ON OBJECT::sales.OpenOrders TO comex_worker_ro;
-- GRANT EXECUTE ON OBJECT::sales.usp_MonthlySales TO comex_worker_ro;

-- DENY on write and administrative surfaces (defense in depth):
-- DENY INSERT, UPDATE, DELETE, ALTER, CONTROL, TAKE OWNERSHIP ON DATABASE::Reporting TO comex_worker_ro;
-- DENY VIEW ANY DATABASE TO comex_worker_ro;
-- DENY SELECT ON SCHEMA::sys TO comex_worker_ro;
