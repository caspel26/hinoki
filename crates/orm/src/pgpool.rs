//! Keep the statement LRU on the physical connection across pool checkouts.
use std::num::NonZeroUsize;
use std::ops::Deref;
use std::sync::Mutex;

use deadpool::managed::{self, Manager, Metrics, RecycleResult};
use deadpool_postgres::ClientWrapper;
use lru::LruCache;
use tokio_postgres::{Error, Statement};

pub(crate) type Object = managed::Object<PgManager>;
pub(crate) type Pool = managed::Pool<PgManager>;
#[derive(Debug)]
pub(crate) struct PgManager(pub(crate) deadpool_postgres::Manager);

#[derive(Debug)]
pub(crate) struct Connection {
    client: ClientWrapper,
    plans: Mutex<LruCache<String, Statement>>,
}

impl Manager for PgManager {
    type Type = Box<Connection>;
    type Error = Error;

    async fn create(&self) -> Result<Self::Type, Error> {
        Ok(Box::new(Connection {
            client: self.0.create().await?,
            plans: Mutex::new(LruCache::new(NonZeroUsize::new(128).unwrap())),
        }))
    }

    async fn recycle(&self, conn: &mut Self::Type, metrics: &Metrics) -> RecycleResult<Error> {
        self.0.recycle(&mut conn.client, metrics).await
    }

    fn detach(&self, conn: &mut Self::Type) {
        self.0.detach(&mut conn.client);
    }
}

impl Deref for Connection {
    type Target = tokio_postgres::Client;
    fn deref(&self) -> &Self::Target {
        &self.client
    }
}

/// Savepoint names are never reused, so caching these statements would only
/// push useful plans out.
fn names_a_savepoint(sql: &str) -> bool {
    ["SAVEPOINT ", "RELEASE ", "ROLLBACK TO "]
        .iter()
        .any(|verb| sql.starts_with(verb))
}

impl Connection {
    pub(crate) async fn prepare_cached(&self, sql: &str) -> Result<Statement, Error> {
        if let Some(plan) = self.plans.lock().unwrap().get(sql) {
            return Ok(plan.clone());
        }
        let plan = self.client.prepare(sql).await?;
        if !names_a_savepoint(sql) {
            self.plans.lock().unwrap().put(sql.to_owned(), plan.clone());
        }
        Ok(plan)
    }

    pub(crate) fn invalidate(&self, sql: &str) {
        self.plans.lock().unwrap().pop(sql);
    }
}
