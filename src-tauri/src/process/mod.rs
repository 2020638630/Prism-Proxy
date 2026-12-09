#[cfg(windows)]
mod windows;
#[cfg(windows)]
pub(crate) use windows::{listener, GatewayProcess};

#[cfg(unix)]
mod unix;
#[cfg(unix)]
pub(crate) use unix::{listener, GatewayProcess};
