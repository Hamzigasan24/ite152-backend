-- Primary schema mechanism: Alembic migrations (alembic upgrade head).
-- This reference SQL is non-destructive and kept for TSQL->any parity review.

/*
ITE 152.1 Bank System - T-SQL reference schema and native routine.
Runtime path: FastAPI uses SQLAlchemy 2.0 ORM models (app/models + app/database)
across SQLite, PostgreSQL, and MSSQL. This script is the dialect-specific DDL
and native stored-routine reference implementation for Microsoft SQL Server.
It is verified by structural parity tests and can be executed in CI against a
dedicated MSSQL instance.
*/

SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
SET NOCOUNT ON;
SET XACT_ABORT ON;
GO

IF OBJECT_ID(N'dbo.usp_transfer_funds', N'P') IS NOT NULL
    DROP PROCEDURE dbo.sp_ExecuteInternalTransfer;
GO
IF OBJECT_ID(N'dbo.usp_transfer_funds', N'P') IS NOT NULL
    DROP PROCEDURE dbo.usp_transfer_funds;
GO

-- Non-destructive reference DDL (Alembic owns versioned migrations).
-- Existing tables are preserved; missing objects are created below.

IF OBJECT_ID(N'dbo.users', N'U') IS NULL
CREATE TABLE dbo.users (
    id UNIQUEIDENTIFIER NOT NULL
        CONSTRAINT df_users_id DEFAULT NEWSEQUENTIALID()
        CONSTRAINT pk_users PRIMARY KEY,
    email VARCHAR(255) NOT NULL,
    full_name NVARCHAR(255) NOT NULL,
    password_hash VARCHAR(255) NOT NULL,
    kyc_status VARCHAR(32) NOT NULL
        CONSTRAINT df_users_kyc_status DEFAULT 'unverified',
    is_active BIT NOT NULL
        CONSTRAINT df_users_is_active DEFAULT 1,
    created_at DATETIMEOFFSET(7) NOT NULL
        CONSTRAINT df_users_created_at DEFAULT SYSDATETIMEOFFSET(),
    updated_at DATETIMEOFFSET(7) NOT NULL
        CONSTRAINT df_users_updated_at DEFAULT SYSDATETIMEOFFSET(),
    CONSTRAINT uq_users_email UNIQUE (email),
    CONSTRAINT ck_users_kyc_status CHECK (
        kyc_status IN ('unverified', 'pending', 'verified', 'rejected')
    )
);
GO

IF OBJECT_ID(N'dbo.bank_accounts', N'U') IS NULL
CREATE TABLE dbo.bank_accounts (
    id UNIQUEIDENTIFIER NOT NULL
        CONSTRAINT df_bank_accounts_id DEFAULT NEWSEQUENTIALID()
        CONSTRAINT pk_bank_accounts PRIMARY KEY,
    user_id UNIQUEIDENTIFIER NOT NULL,
    account_number VARCHAR(32) NOT NULL,
    currency VARCHAR(3) NOT NULL
        CONSTRAINT df_bank_accounts_currency DEFAULT 'USD',
    balance DECIMAL(18,2) NOT NULL
        CONSTRAINT df_bank_accounts_balance DEFAULT 0,
    status VARCHAR(32) NOT NULL
        CONSTRAINT df_bank_accounts_status DEFAULT 'active',
    created_at DATETIMEOFFSET(7) NOT NULL
        CONSTRAINT df_bank_accounts_created_at DEFAULT SYSDATETIMEOFFSET(),
    updated_at DATETIMEOFFSET(7) NOT NULL
        CONSTRAINT df_bank_accounts_updated_at DEFAULT SYSDATETIMEOFFSET(),
    CONSTRAINT uq_bank_accounts_account_number UNIQUE (account_number),
    CONSTRAINT fk_bank_accounts_users FOREIGN KEY (user_id)
        REFERENCES dbo.users (id) ON DELETE CASCADE,
    CONSTRAINT ck_bank_accounts_balance_nonnegative CHECK (balance >= 0 OR is_system_account = 1),
    CONSTRAINT ck_bank_accounts_currency CHECK (
        currency = UPPER(currency) AND LEN(currency) = 3
    ),
    CONSTRAINT ck_bank_accounts_status CHECK (
        status IN ('active', 'frozen', 'closed')
    )
);
GO

CREATE INDEX ix_bank_accounts_user_id
    ON dbo.bank_accounts (user_id);
GO

IF OBJECT_ID(N'dbo.ledger_transactions', N'U') IS NULL
CREATE TABLE dbo.ledger_transactions (
    id BIGINT IDENTITY(1,1) NOT NULL
        CONSTRAINT pk_ledger_transactions PRIMARY KEY,
    reference VARCHAR(64) NOT NULL,
    account_id UNIQUEIDENTIFIER NOT NULL,
    counterparty_account_id UNIQUEIDENTIFIER NULL,
    transaction_type VARCHAR(32) NOT NULL,
    status VARCHAR(32) NOT NULL
        CONSTRAINT df_ledger_transactions_status DEFAULT 'pending',
    amount DECIMAL(18,2) NOT NULL,
    balance_after DECIMAL(18,2) NULL,
    description NVARCHAR(512) NULL,
    created_at DATETIMEOFFSET(7) NOT NULL
        CONSTRAINT df_ledger_transactions_created_at DEFAULT SYSDATETIMEOFFSET(),
    updated_at DATETIMEOFFSET(7) NOT NULL
        CONSTRAINT df_ledger_transactions_updated_at DEFAULT SYSDATETIMEOFFSET(),
    CONSTRAINT uq_ledger_transactions_reference UNIQUE (reference),
    CONSTRAINT fk_ledger_transactions_account FOREIGN KEY (account_id)
        REFERENCES dbo.bank_accounts (id),
    CONSTRAINT fk_ledger_transactions_counterparty FOREIGN KEY (counterparty_account_id)
        REFERENCES dbo.bank_accounts (id),
    CONSTRAINT ck_ledger_transactions_type CHECK (
        transaction_type IN ('deposit', 'withdrawal', 'transfer', 'refund')
    ),
    CONSTRAINT ck_ledger_transactions_status CHECK (
        status IN ('pending', 'completed', 'failed', 'reversed')
    ),
    CONSTRAINT ck_ledger_transactions_amount_nonzero CHECK (amount <> 0)
);
GO

CREATE INDEX ix_ledger_transactions_account_id
    ON dbo.ledger_transactions (account_id);
GO

CREATE INDEX ix_ledger_transactions_counterparty_account_id
    ON dbo.ledger_transactions (counterparty_account_id);
GO

CREATE INDEX ix_ledger_transactions_account_created_at
    ON dbo.ledger_transactions (account_id, created_at DESC);
GO

IF OBJECT_ID(N'dbo.webhook_events', N'U') IS NULL
CREATE TABLE dbo.webhook_events (
    id BIGINT IDENTITY(1,1) NOT NULL
        CONSTRAINT pk_webhook_events PRIMARY KEY,
    provider VARCHAR(50) NOT NULL
        CONSTRAINT df_webhook_events_provider DEFAULT 'internal',
    provider_event_id VARCHAR(128) NOT NULL,
    event_type VARCHAR(100) NOT NULL,
    payload NVARCHAR(MAX) NOT NULL,
    processed BIT NOT NULL
        CONSTRAINT df_webhook_events_processed DEFAULT 0,
    received_at DATETIMEOFFSET(7) NOT NULL
        CONSTRAINT df_webhook_events_received_at DEFAULT SYSDATETIMEOFFSET(),
    processed_at DATETIMEOFFSET(7) NULL,
    CONSTRAINT uq_webhook_events_provider_event UNIQUE (provider, provider_event_id),
    CONSTRAINT ck_webhook_events_payload_json CHECK (ISJSON(payload) = 1)
);
GO

IF OBJECT_ID(N'dbo.refresh_tokens', N'U') IS NULL
CREATE TABLE dbo.refresh_tokens (
    id          BIGINT IDENTITY(1,1) NOT NULL
        CONSTRAINT pk_refresh_tokens PRIMARY KEY,
    user_id     UNIQUEIDENTIFIER NOT NULL,
    token_hash  NVARCHAR(128) NOT NULL,
    expires_at  DATETIMEOFFSET(7) NOT NULL,
    revoked_at  DATETIMEOFFSET(7) NULL,
    created_at  DATETIMEOFFSET(7) NOT NULL
        CONSTRAINT df_refresh_tokens_created_at DEFAULT SYSDATETIMEOFFSET(),
    CONSTRAINT uq_refresh_tokens_token_hash UNIQUE (token_hash),
    CONSTRAINT fk_refresh_tokens_users FOREIGN KEY (user_id)
        REFERENCES dbo.users (id) ON DELETE CASCADE
);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'ix_refresh_tokens_user_expires_at' AND object_id = OBJECT_ID(N'dbo.refresh_tokens'))
CREATE INDEX ix_refresh_tokens_user_expires_at
    ON dbo.refresh_tokens (user_id, expires_at);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'ix_webhook_events_processed_received_at' AND object_id = OBJECT_ID(N'dbo.webhook_events'))
CREATE INDEX ix_webhook_events_processed_received_at
    ON dbo.webhook_events (processed, received_at);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'ix_webhook_events_unprocessed' AND object_id = OBJECT_ID(N'dbo.webhook_events'))
CREATE INDEX ix_webhook_events_unprocessed
    ON dbo.webhook_events (received_at)
    WHERE processed = 0;
GO

CREATE PROCEDURE dbo.sp_ExecuteInternalTransfer
    @sender_user_id UNIQUEIDENTIFIER,
    @from_account_id UNIQUEIDENTIFIER,
    @to_account_id UNIQUEIDENTIFIER,
    @amount DECIMAL(18,2),
    @reference VARCHAR(64),
    @description NVARCHAR(512) = NULL
AS
BEGIN
    SET NOCOUNT ON;
    SET XACT_ABORT ON;

    DECLARE @from_balance DECIMAL(18,2);
    DECLARE @to_balance DECIMAL(18,2);
    DECLARE @from_status VARCHAR(32);
    DECLARE @to_status VARCHAR(32);
    DECLARE @from_currency VARCHAR(3);
    DECLARE @to_currency VARCHAR(3);
    DECLARE @sender_kyc_status VARCHAR(32);
    DECLARE @sender_is_active BIT;

    DECLARE @locked TABLE (
        id UNIQUEIDENTIFIER NOT NULL PRIMARY KEY,
        balance DECIMAL(18,2) NOT NULL,
        status VARCHAR(32) NOT NULL,
        currency VARCHAR(3) NOT NULL
    );

    BEGIN TRY
        IF @from_account_id = @to_account_id
        BEGIN
            THROW 50001, 'Source and destination accounts must differ.', 1;
        END;

        IF @amount IS NULL OR @amount <= 0
        BEGIN
            THROW 50002, 'Transfer amount must be positive.', 1;
        END;

        IF @reference IS NULL OR LEN(LTRIM(RTRIM(@reference))) = 0
        BEGIN
            THROW 50003, 'Transfer reference is required.', 1;
        END;

        IF LEN(@reference) > 60
        BEGIN
            THROW 50007, 'Transfer reference must be 60 characters or fewer.', 1;
        END;

        BEGIN TRANSACTION;

        SELECT @sender_kyc_status = kyc_status, @sender_is_active = is_active
        FROM dbo.users WITH (UPDLOCK, HOLDLOCK)
        WHERE id = @sender_user_id;

        IF @sender_kyc_status IS NULL OR @sender_is_active <> 1
        BEGIN
            THROW 50010, 'Sender is not eligible to transfer funds.', 1;
        END;

        IF @sender_kyc_status <> 'VERIFIED'
        BEGIN
            THROW 50011, 'KYC verification is required to transfer funds.', 1;
        END;

        INSERT INTO @locked (id, balance, status, currency)
        SELECT TOP (2) id, balance, status, currency
        FROM dbo.bank_accounts WITH (UPDLOCK, HOLDLOCK)
        WHERE id IN (@from_account_id, @to_account_id)
        ORDER BY id;

        IF (SELECT COUNT(*) FROM @locked) <> 2
        BEGIN
            THROW 50004, 'One or both accounts were not found.', 1;
        END;

        IF NOT EXISTS (
            SELECT 1 FROM dbo.bank_accounts WHERE id = @from_account_id AND user_id = @sender_user_id
        )
        BEGIN
            THROW 50004, 'Source account not found.', 1;
        END;

        SELECT @from_balance = balance,
               @from_status = status,
               @from_currency = currency
        FROM @locked
        WHERE id = @from_account_id;

        SELECT @to_balance = balance,
               @to_status = status,
               @to_currency = currency
        FROM @locked
        WHERE id = @to_account_id;

        IF @from_status <> 'active' OR @to_status <> 'active'
        BEGIN
            THROW 50005, 'Both accounts must be active.', 1;
        END;

        IF @from_currency <> @to_currency
        BEGIN
            THROW 50009, 'Accounts must use the same currency.', 1;
        END;

        IF @from_balance < @amount
        BEGIN
            THROW 50006, 'Insufficient funds.', 1;
        END;

        IF EXISTS (
            SELECT 1
            FROM dbo.ledger_transactions
            WHERE reference IN (@reference + '-OUT', @reference + '-IN')
        )
        BEGIN
            THROW 50008, 'Duplicate transfer reference.', 1;
        END;

        SET @from_balance = @from_balance - @amount;
        SET @to_balance = @to_balance + @amount;

        UPDATE dbo.bank_accounts
        SET balance = balance - @amount,
            updated_at = SYSDATETIMEOFFSET()
        WHERE id = @from_account_id;

        UPDATE dbo.bank_accounts
        SET balance = balance + @amount,
            updated_at = SYSDATETIMEOFFSET()
        WHERE id = @to_account_id;

        INSERT INTO dbo.ledger_transactions (
            reference,
            account_id,
            counterparty_account_id,
            transaction_type,
            status,
            amount,
            balance_after,
            description
        )
        VALUES
            (
                @reference + '-OUT',
                @from_account_id,
                @to_account_id,
                'transfer',
                'completed',
                -@amount,
                @from_balance,
                @description
            ),
            (
                @reference + '-IN',
                @to_account_id,
                @from_account_id,
                'transfer',
                'completed',
                @amount,
                @to_balance,
                @description
            );

        COMMIT TRANSACTION;

        SELECT
            CAST(1 AS BIT) AS success,
            @reference AS transfer_reference,
            @from_account_id AS from_account_id,
            @to_account_id AS to_account_id,
            @amount AS transfer_amount,
            @from_balance AS from_balance,
            @to_balance AS to_balance;
    END TRY
    BEGIN CATCH
        IF @@TRANCOUNT > 0
            ROLLBACK TRANSACTION;
        THROW;
    END CATCH;
END;
GO

/* Compatibility wrapper retained for reference; runtime uses SQLAlchemy. */
CREATE PROCEDURE dbo.usp_transfer_funds
    @from_account_id UNIQUEIDENTIFIER,
    @to_account_id UNIQUEIDENTIFIER,
    @amount DECIMAL(18,2),
    @reference VARCHAR(64),
    @description NVARCHAR(512) = NULL
AS
BEGIN
    DECLARE @sender_user_id UNIQUEIDENTIFIER;
    SELECT @sender_user_id = user_id FROM dbo.bank_accounts WHERE id = @from_account_id;
    EXEC dbo.sp_ExecuteInternalTransfer
        @sender_user_id = @sender_user_id,
        @from_account_id = @from_account_id,
        @to_account_id = @to_account_id,
        @amount = @amount,
        @reference = @reference,
        @description = @description;
END;
GO


-- Saved recipients
IF OBJECT_ID(N'dbo.saved_recipients', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.saved_recipients (
        id UNIQUEIDENTIFIER NOT NULL PRIMARY KEY,
        user_id UNIQUEIDENTIFIER NOT NULL CONSTRAINT fk_saved_recipients_user REFERENCES dbo.users(id) ON DELETE CASCADE,
        recipient_account_number NVARCHAR(32) NOT NULL,
        nickname NVARCHAR(64) NULL,
        created_at DATETIMEOFFSET(0) NOT NULL CONSTRAINT df_saved_recipients_created_at DEFAULT (SYSDATETIMEOFFSET()),
        CONSTRAINT uq_saved_recipients_user_account UNIQUE (user_id, recipient_account_number)
    );
    CREATE INDEX ix_saved_recipients_user_id ON dbo.saved_recipients(user_id);
END;
