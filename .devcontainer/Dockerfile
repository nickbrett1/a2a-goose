FROM mcr.microsoft.com/devcontainers/rust:1-bookworm
# Node is NOT installed from apt here: devcontainer.json already installs it
# through the devcontainers "node" feature (nvm). A second, apt-provided Node
# puts Debian's own corepack at /usr/share/nodejs/corepack, and the feature's
# `corepack enable` then picks that old corepack up instead of the nvm-bundled
# one and dies (devcontainer-features-install.sh exit 1) - the whole image
# build fails:
#   EACCES: permission denied, symlink '../share/nodejs/corepack/dist/pnpm.js'
#     -> '/usr/bin/pnpm'
# The node feature's PATH entry is what makes node/npm available to the
# post-create scripts, so nothing here needs the apt package.
RUN apt-get update && export DEBIAN_FRONTEND=noninteractive \
    && apt-get -y install --no-install-recommends git socat curl gnupg openssh-server mosh micro libevent-dev libncurses-dev pkg-config bison build-essential xclip \
    && curl -sLf --retry 3 --tlsv1.2 --proto "=https" 'https://packages.doppler.com/public/cli/gpg.DE2A7741A397C129.key' | gpg --dearmor -o /usr/share/keyrings/doppler-archive-keyring.gpg \
    && echo "deb [signed-by=/usr/share/keyrings/doppler-archive-keyring.gpg] https://packages.doppler.com/public/cli/deb/debian any-version main" | tee /etc/apt/sources.list.d/doppler-cli.list \
    && apt-get update && apt-get install -y doppler


# Build a current tmux from source (Debian bookworm's apt tmux is old).
# Bump TMUX_VERSION (and TMUX_SHA256) to keep tmux up to date.
ARG TMUX_VERSION=3.7b
ARG TMUX_SHA256=87f2e99e3b685973f2ca002ffd6ed7e51a5744f7009daae5a15670b6d532db96
RUN curl -fsSL -o /tmp/tmux.tar.gz "https://github.com/tmux/tmux/releases/download/${TMUX_VERSION}/tmux-${TMUX_VERSION}.tar.gz" \
    && echo "${TMUX_SHA256}  /tmp/tmux.tar.gz" | sha256sum -c - \
    && mkdir -p /tmp/tmux-src \
    && tar -xzf /tmp/tmux.tar.gz -C /tmp/tmux-src --strip-components=1 \
    && cd /tmp/tmux-src \
    && ./configure --prefix=/usr/local \
    && make -j"$(nproc)" \
    && make install \
    && rm -rf /tmp/tmux.tar.gz /tmp/tmux-src
USER vscode
ENV USER_HOME_DIR=/home/vscode
# The goose installer downloads the release tarball to the current working
# directory (curl --output <name>), which is '/' by default and not writable by
# the non-root 'vscode' user -> "Failed to download" (curl exit 23). Run
# vscode-user steps from a writable home directory.
WORKDIR /home/vscode

RUN if [ -d "$HOME/.oh-my-zsh" ]; then rm -rf "$HOME/.oh-my-zsh"; fi \
    && sh -c "$(curl -fsSL https://raw.githubusercontent.com/ohmyzsh/ohmyzsh/master/tools/install.sh)" "" --unattended \
    && git clone https://github.com/zsh-users/zsh-syntax-highlighting.git $HOME/.oh-my-zsh/custom/plugins/zsh-syntax-highlighting \
    && git clone https://github.com/zsh-users/zsh-autosuggestions $HOME/.oh-my-zsh/custom/plugins/zsh-autosuggestions \
    && git clone --depth=1 https://github.com/romkatv/powerlevel10k.git $HOME/.oh-my-zsh/custom/themes/powerlevel10k \
    && curl -fsSL https://antigravity.google/cli/install.sh | bash \
    && mkdir -p "$HOME/.local/bin" \
    && GOOSE_ARCH="$(uname -m | sed 's/arm64/aarch64/')" \
    && GOOSE_ASSET="goose-${GOOSE_ARCH}-unknown-linux-gnu.tar.bz2" \
    && GOOSE_TAG="$(curl -fsSL --retry 3 --retry-all-errors --retry-delay 3 https://api.github.com/repos/aaif-goose/goose/releases/latest | sed -n 's/.*"tag_name": "\([^"]*\)".*/\1/p' || true)" \
    && if [ -z "$GOOSE_TAG" ]; then echo "WARN: could not resolve latest goose tag; using 'stable'"; fi \
    && rm -f /tmp/goose.tar.bz2 \
    && for TAG in ${GOOSE_TAG:-} stable; do echo "Trying goose ${TAG} (${GOOSE_ARCH})..."; if curl -fsSL --retry 2 --retry-all-errors --retry-delay 2 -o /tmp/goose.tar.bz2 "https://github.com/aaif-goose/goose/releases/download/${TAG}/${GOOSE_ASSET}"; then GOOSE_TAG="$TAG"; break; fi; echo "WARN: ${TAG} has no ${GOOSE_ASSET}; trying the next tag"; done \
    && [ -s /tmp/goose.tar.bz2 ] || { echo "ERROR: no goose release provides ${GOOSE_ASSET}"; exit 1; } \
    && echo "Installing goose ${GOOSE_TAG} (${GOOSE_ARCH})..." \
    && mkdir -p /tmp/goose-extract \
    && tar -xjf /tmp/goose.tar.bz2 -C /tmp/goose-extract \
    && install -m 0755 /tmp/goose-extract/goose "$HOME/.local/bin/goose" \
    && "$HOME/.local/bin/goose" --version \
    && rm -rf /tmp/goose.tar.bz2 /tmp/goose-extract

# Add local tools and goose to PATH for the non-root user
ENV PATH="$USER_HOME_DIR/.local/bin:$PATH"

RUN mkdir -p $HOME/.wrangler

USER root

# Ensure zsh is the default shell for the vscode user
RUN chsh -s /usr/bin/zsh vscode

COPY --chown=vscode:vscode .zshrc .p10k.zsh /home/vscode/

# Create the .ssh directory
RUN mkdir -p /home/vscode/.ssh

# Dynamically pull all your public keys from GitHub
RUN curl -fsSL https://github.com/nickbrett1.keys > /home/vscode/.ssh/authorized_keys

# Set permissions
RUN chown -R vscode:vscode /home/vscode/.ssh \
    && chmod 700 /home/vscode/.ssh \
    && chmod 600 /home/vscode/.ssh/authorized_keys

USER vscode
