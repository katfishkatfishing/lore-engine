import sys
import os
sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

# clean up Hugging Face warning spam in terminal
os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"
os.environ["TOKENIZERS_PARALLELISM"] = "false"

import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv
import sqlite3
import re
from datetime import datetime, timedelta
from ai import ask, SYSTEM_PROMPT
from features import get_trivia
from wordle import game_state
import traceback
import time
import difflib
import random
import asyncio
from google.genai import types
from database import genai_client, get_collection, _refresh_name_caches, generate_with_fallback
from assessment import generate_stats, generate_impersonation, generate_receipts, generate_three_word_summary, generate_comparison
from preferences import get_member_preferences, get_all_cached_preferences_block

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))

# load discord bot token & channel id from env
load_dotenv()
TOKEN = os.getenv('DISCORD_TOKEN')

channel_id_str = os.getenv('LEADERBOARD_CHANNEL_ID')
LEADERBOARD_CHANNEL_ID = int(channel_id_str) if channel_id_str else 0


# initialise chromadb (shared singleton client)
collection = get_collection()


# initialise sqlite for vote
conn = sqlite3.connect(os.path.join(BASE_DIR, "vote.db"))
cursor = conn.cursor()

cursor.execute('''CREATE TABLE IF NOT EXISTS quote_stats (
                    quote_id TEXT PRIMARY KEY,
                    upvotes INTEGER DEFAULT 0,
                    downvotes INTEGER DEFAULT 0)''')

cursor.execute('''CREATE TABLE IF NOT EXISTS user_votes (
                    quote_id TEXT,
                    user_id TEXT,
                    last_vote_date TEXT,
                    PRIMARY KEY (quote_id, user_id))''')

# invis map bot msg to quote
cursor.execute('''CREATE TABLE IF NOT EXISTS lookup_messages (
                    message_id TEXT PRIMARY KEY,
                    quote_id TEXT)''')

cursor.execute('''CREATE TABLE IF NOT EXISTS bot_settings (
                    setting_name TEXT PRIMARY KEY,
                    setting_value TEXT)''')

# upgtade old database to support changing votes
cursor.execute("PRAGMA table_info(user_votes)")
columns = [col[1] for col in cursor.fetchall()]
if "vote_type" not in columns:
    cursor.execute("ALTER TABLE user_votes ADD COLUMN vote_type TEXT DEFAULT 'SKIP'")
conn.commit()

# bot permissions
intents = discord.Intents.default()
intents.message_content = True
intents.reactions = True 
bot = commands.Bot(command_prefix="!", intents=intents)

#scrape name
def _build_aliases(member: discord.Member) -> list[str]:
    base_names = [member.display_name, member.name, member.global_name, member.nick]
    aliases = set()
    for name in base_names:
        if name:
            aliases.add(name)
            aliases.add(name.lower())
            aliases.add(name.capitalize())
    return list(aliases)

@bot.event
async def on_ready():
    print(f'Hollo why am i doing this {bot.user.name}')
    print("chromadb library loaded")
    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} app command(s) successfully!")
    except Exception as e:
        print(f"Failed to sync commands: {e}")

    if not leaderboard_loop.is_running():
        leaderboard_loop.start()

    asyncio.create_task(asyncio.to_thread(_refresh_name_caches, collection))

# helper function for leaderboard
def get_leaderboard_text(time_pattern, limit, title):
    cursor.execute('''
        SELECT quote_id, 
               SUM(CASE WHEN vote_type = 'UP' THEN 1 ELSE 0 END) - 
               SUM(CASE WHEN vote_type = 'DOWN' THEN 1 ELSE 0 END) as score
        FROM user_votes 
        WHERE last_vote_date LIKE ? 
        GROUP BY quote_id 
        HAVING score > 0
        ORDER BY score DESC 
        LIMIT ?
    ''', (time_pattern, limit))
    results = cursor.fetchall()
    
    if not results:
        return f"*No positive votes cast yet for {title}!*\n"
        
    text = ""
    for i, (q_id, score) in enumerate(results):
        # force qid to be a str
        c_result = collection.get(ids=[str(q_id)])
        
        if c_result and c_result.get('documents') and len(c_result['documents']) > 0:
            quote_text = c_result['documents'][0]
            if len(quote_text) > 100:
                quote_text = quote_text[:97] + "..."
                
            metadata = c_result['metadatas'][0] if c_result.get('metadatas') and len(c_result['metadatas']) > 0 else {}
            author = metadata.get('messager_name', 'Unknown User')
            
            text += f"**{i+1}.** \"{quote_text}\" - **{author}** ({score} pts)\n"
            
    if text == "":
        return f"*No positive votes cast yet for {title}!*\n"
        
    return text


# 1a. automated leaderbaord background
@tasks.loop(hours=1)
async def leaderboard_loop():
    await bot.wait_until_ready()
    
    channel = bot.get_channel(LEADERBOARD_CHANNEL_ID)
    if not channel:
        return
        
    now = datetime.now()
    tomorrow = now + timedelta(days=1)
    
    if tomorrow.month != now.month and now.hour == 23:
        current_month_str = now.strftime("%Y-%m")
        cursor.execute("SELECT setting_value FROM bot_settings WHERE setting_name='last_monthly_sent'")
        row = cursor.fetchone()
        
        if not row or row[0] != current_month_str:
            monthly_text = get_leaderboard_text(f"{current_month_str}-%", 5, "this month")
            
            response = f"🏆 **Top 5 Quotes of {now.strftime('%B %Y')}** 🏆\n\n{monthly_text}"
            await channel.send(response)
            
            cursor.execute("INSERT OR REPLACE INTO bot_settings (setting_name, setting_value) VALUES ('last_monthly_sent', ?)", (current_month_str,))
            conn.commit()
            
        if tomorrow.year != now.year:
            current_year_str = now.strftime("%Y")
            cursor.execute("SELECT setting_value FROM bot_settings WHERE setting_name='last_yearly_sent'")
            row = cursor.fetchone()
            
            if not row or row[0] != current_year_str:
                yearly_text = get_leaderboard_text(f"{current_year_str}-%", 3, "this year")
                
                response = f"👑 **BEST QUOTES OF {current_year_str}** 👑\n\n{yearly_text}"
                await channel.send(response)
                
                cursor.execute("INSERT OR REPLACE INTO bot_settings (setting_name, setting_value) VALUES ('last_yearly_sent', ?)", (current_year_str,))
                conn.commit()



# 1b. archive background
@bot.event
async def on_message(message):
    if message.author == bot.user:
        return
    if message.content.startswith('!') or message.content.startswith('/'):
        await bot.process_commands(message) 
        return
    if not message.content.strip():
        return

    try:
        channel_name = getattr(message.channel, "name", "DM")
        await asyncio.to_thread(
            collection.upsert,
            documents=[message.content],
            metadatas=[{
                "messager_id": str(message.author.id),
                "messager_name": message.author.display_name,
                "recorded_by": "System Auto-Log",
                "channel": channel_name,
                "is_special": "False"
            }],
            ids=[str(message.id)]
        )
    except Exception as e:
        print(f"Error auto-logging message: {e}")

    await bot.process_commands(message)


# 2. emoji save and reaction save system
@bot.event
async def on_raw_reaction_add(payload):
    if payload.user_id == bot.user.id:
        return
    # change emoji to whatever for trigger
    TARGET_EMOJI = "🔖" 
    UPVOTE = "⬆️"
    DOWNVOTE = "⬇️"
    SKIP = "❌"

    if str(payload.emoji) not in [TARGET_EMOJI, UPVOTE, DOWNVOTE, SKIP]:
        return

    channel = bot.get_channel(payload.channel_id)
    if not channel:
        channel = await bot.fetch_channel(payload.channel_id)

    message = await channel.fetch_message(payload.message_id)
    server = bot.get_guild(payload.guild_id)
    reacter = await server.fetch_member(payload.user_id)

    # bookmark
    if str(payload.emoji) == TARGET_EMOJI:
        if not message.content or not message.content.strip():
            return

        quote_id = str(message.id)
        try:
            channel_name = getattr(channel, "name", "DM")
            await asyncio.to_thread(
                collection.upsert,
                documents=[message.content],
                metadatas=[{
                    "messager_id": str(message.author.id),
                    "messager_name": message.author.display_name,
                    "recorded_by": reacter.display_name,
                    "channel": channel_name,
                    "is_special": "True"
                }],
                ids=[quote_id]
            )

            await channel.send(f" Okok got u, bookmark liao. *Saved quote from **{message.author.display_name}**.")
        except Exception as e:
            print(f"Failed to archive via reaction: {e}")

    # voting system
    if str(payload.emoji) in [UPVOTE, DOWNVOTE, SKIP]:
        if message.author != bot.user:
            return

        # fetch quote_id from database using msg id
        cursor.execute("SELECT quote_id FROM lookup_messages WHERE message_id=?", (str(payload.message_id),))
        lookup_row = cursor.fetchone()

        if not lookup_row:
            return

        quote_id = lookup_row[0]
        today = datetime.now().strftime("%Y-%m-%d")
        user_id = str(reacter.id)


        # determine what button pressed
        if str(payload.emoji) == UPVOTE:
            new_vote = 'UP'
        elif str(payload.emoji) == DOWNVOTE:
            new_vote = 'DOWN'
        else:
            new_vote = 'SKIP'

        cursor.execute("SELECT last_vote_date, vote_type FROM user_votes WHERE quote_id=? AND user_id=?", (quote_id, user_id))
        row = cursor.fetchone()

        if row and row[0] == today:
            old_vote = row[1]

            if old_vote == new_vote:
            # alr interacted tdy
                try:
                    await message.remove_reaction(payload.emoji, reacter)
                    await channel.send(f"Already voted or skip la u want be najib meh?", delete_after=8.0)
                except discord.Forbidden:
                    pass
                return
            else:
                # changed vote
                if old_vote == 'UP':
                    cursor.execute("UPDATE quote_stats SET upvotes = upvotes - 1 WHERE quote_id=?", (quote_id,))
                elif old_vote == 'DOWN':
                    cursor.execute("UPDATE quote_stats SET downvotes = downvotes - 1 WHERE quote_id=?", (quote_id,))
                    
                if new_vote == 'UP':
                    cursor.execute("UPDATE quote_stats SET upvotes = upvotes + 1 WHERE quote_id=?", (quote_id,))
                elif new_vote == 'DOWN':
                    cursor.execute("UPDATE quote_stats SET downvotes = downvotes + 1 WHERE quote_id=?", (quote_id,))
                    
                cursor.execute("UPDATE user_votes SET vote_type=? WHERE quote_id=? AND user_id=?", (new_vote, quote_id, user_id))
                conn.commit()
                action_reply = f"Changed vote to {payload.emoji}!"
        else:
            # first vote today
            if new_vote == 'UP':
                cursor.execute("""
                    INSERT INTO quote_stats (quote_id, upvotes, downvotes) VALUES (?, 1, 0)
                    ON CONFLICT(quote_id) DO UPDATE SET upvotes = upvotes + 1
                """, (quote_id,))
            elif new_vote == 'DOWN':
                cursor.execute("""
                    INSERT INTO quote_stats (quote_id, upvotes, downvotes) VALUES (?, 0, 1)
                    ON CONFLICT(quote_id) DO UPDATE SET downvotes = downvotes + 1
                """, (quote_id,))
                
            cursor.execute("""
                INSERT INTO user_votes (quote_id, user_id, last_vote_date, vote_type) VALUES (?, ?, ?, ?)
                ON CONFLICT(quote_id, user_id) DO UPDATE SET last_vote_date = ?, vote_type = ?
            """, (quote_id, user_id, today, new_vote, today, new_vote))
            conn.commit()
            action_reply = f"Voted {payload.emoji}!"

        # remove reaction asap
        try:
            await message.remove_reaction(payload.emoji, reacter)
        except discord.Forbidden:
            pass

        # fetch updated total n edit message
        cursor.execute("SELECT upvotes, downvotes FROM quote_stats WHERE quote_id=?", (quote_id,))
        new_stats = cursor.fetchone()

        if new_stats:
            # replace votes with regex
            new_content = re.sub(
                r'📊 \*\*Votes:\*\* ⬆️ \d+ \| ⬇️ \d+',
                f'📊 **Votes:** ⬆️ {new_stats[0]} | ⬇️ {new_stats[1]}',
                message.content
            )
            await message.edit(content=new_content)

        try:
            await channel.send(f"✅ {reacter.mention} {action_reply}", delete_after=5.0)
        except:
            pass



# 3. /ping command
@bot.tree.command(name="ping", description="Check if the librarian is awake")
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message('AHHHH IM HERE LA SHUT IT')


# 4. /lookup command
@bot.tree.command(name="lookup", description="Search the archive logs")
@app_commands.describe(
    search_query="What do you want to find?",
    is_special="True for special quotes, False for auto-log, empty for both",
    by_user="Search for quotes by user, blank for anyone"
)

async def lookup(
    interaction: discord.Interaction,
    search_query: str,
    is_special: bool = None,
    by_user: discord.User = None
    ):

    await interaction.response.defer()

    # lookup [] filter
    where_conditions = []

    if is_special is not None:
        where_conditions.append({"is_special": "True" if is_special else "False"})

    if by_user is not None:
        # match discord id
        where_conditions.append({"messager_id": str(by_user.id)})

    # chromaDB formatting for multiple filter
    where_clause = None
    if len(where_conditions) == 1:
        where_clause = where_conditions[0]
    elif len(where_conditions) > 1:
        where_clause = {"$and": where_conditions}

    # search parameter setup
    query_kwargs = {
        "query_texts": [search_query],
        "n_results": 1
    }

    # apply filter only if filled
    if where_clause:
        query_kwargs["where"] = where_clause

    # search database
    try:
        results = await asyncio.to_thread(lambda: collection.query(**query_kwargs))

        if results['documents'] and results['documents'][0]:
            best_quote = results["documents"][0][0]
            # in case metadata empty
            metadata = results['metadatas'][0][0] if results['metadatas'] and results['metadatas'][0] else {}
            quote_id = results['ids'][0][0]

            # fetch data n prevent keylog on old metadata
            author_name = metadata.get('messager_name', 'Unknown User')
            recorded_by = metadata.get('recorded_by', 'System Auto-Log')
            channel_name = metadata.get('channel', 'unknown-channel')

            cursor.execute("SELECT upvotes, downvotes FROM quote_stats WHERE quote_id=?", (quote_id,))
            row = cursor.fetchone()
            upvotes, downvotes = row if row else (0, 0)

            response = f'"{best_quote}" \n'
            response += f"- **{author_name}** (Logged via {recorded_by} in #{channel_name})"
            # zero space link to hide ID
            response += f"📊 **Votes:** ⬆️ {upvotes} | ⬇️ {downvotes}"

            msg = await interaction.followup.send(response, wait=True)

            cursor.execute("INSERT OR REPLACE INTO lookup_messages (message_id, quote_id) VALUES (?, ?)", (str(msg.id), quote_id))
            conn.commit()

            await msg.add_reaction("⬆️")
            await msg.add_reaction("⬇️")
            await msg.add_reaction("❌")
        else:
            await interaction.followup.send("tak ada la u sendiri cari la")

    except Exception as e:
        print(f"Lookup error: {e}")
        await interaction.followup.send("❌ Something went wrong while searching the library.")




# 5. ...>app>save quote
@bot.tree.context_menu(name="Save Quote")
async def save_quote_context(interaction: discord.Interaction, message: discord.Message):
    if not message.content.strip():
        await interaction.response.send_message("❌ Blind is it tryna save empty message do wat?", ephemeral= True)
        return

    quote_id= str(message.id)

    try: 
        channel_name = getattr(interaction.channel, "name", "DM") if interaction.channel else "DM"
        await asyncio.to_thread(
            collection.upsert,
            documents=[message.content],
            metadatas=[{
                "messager_id": str(message.author.id),
                "messager_name": message.author.display_name,
                "recorded_by": interaction.user.display_name,
                "channel": channel_name,
                "is_special": "True"
            }],
            ids= [quote_id]
        )
        await interaction.response.send_message(f"KK tunggu saya tulis quote ni from **{message.author.display_name}***.")
    except Exception as e:
        print(f"fail to save via context menu: {e}")
        await interaction.response.send_message("❌ gg cant save quote idk why", ephemeral= True)


# 6. !save
@bot.command(name="save")
async def save_prefix(ctx):
    # check if user reply
    if not ctx.message.reference:
        await ctx.send("❌ Reply a message with '!save' la be hiao sio?")
        return

    try:
        # fetch message replied to
        message= await ctx.channel.fetch_message(ctx.message.reference.message_id)
        
        if not message.content.strip():
            await ctx.send("❌Blind is it replying to empty message?")
            return
    
        quote_id= str(message.id)
    
        channel_name = getattr(ctx.channel, "name", "DM")
        await asyncio.to_thread(
            collection.upsert,
            documents=[message.content],
            metadatas=[{
                "messager_id": str(message.author.id),
                "messager_name": message.author.display_name,
                "recorded_by": ctx.author.display_name,
                "channel": channel_name,
                "is_special": "True"
            }],
            ids=[quote_id]
        )
        
        await ctx.send(f"🔖 *Archived succesfully* Saved quote from **{message.author.display_name}**.")
    except Exception as e:
        print(f"Failed to save via !save:{e}")
        await ctx.send("❌ Failed to archive the quote.")



# 7. /leaderboard
@bot.tree.command(name="leaderboard", description="Show the best quotes of the month and year!")
async def leaderboard(interaction: discord.Interaction):
    await interaction.response.defer()
    
    try:
        now = datetime.now()
        current_month = now.strftime("%Y-%m")
        current_year = now.strftime("%Y")
        
        monthly_text = get_leaderboard_text(f"{current_month}-%", 5, "this month")
        yearly_text = get_leaderboard_text(f"{current_year}-%", 3, "this year")
        
        response = "🏆 **THE LIBRARIAN'S LEADERBOARD** 🏆\n\n"
        response += f"📅 **Monthly Top 5 ({now.strftime('%B')})**\n{monthly_text}\n"
        response += f"👑 **Yearly Top 3 ({now.strftime('%Y')})**\n{yearly_text}"
        
        await interaction.followup.send(response)
    except Exception as e:
        print(f"Leaderboard crash: {e}")
        await interaction.followup.send(f"❌ leaderboard crashed! Check bot terminal: `{e}`")


# 8. /ask
@bot.tree.command(name="ask", description="Ask the Librarian a question about the server history!")
@app_commands.describe(question="What do you want to know?")
async def ask_lore(interaction: discord.Interaction, question: str):
    await interaction.response.defer()

    try:
        # call gemini RAG function from ai.py
        result = await asyncio.wait_for(
            ask(question),
            timeout = 25.0
            )

        response = f"**Q: {question}**\n\n{result['answer']}"
        await interaction.followup.send(response)
    except asyncio.TimeoutError:
        await interaction.followup.send("Someone haording gemini server i think")
    except Exception as e:
        await interaction.followup.send(f"❌ More credits maybe lol?: `{e}`")


# 9./trivia
@bot.tree.command(name="trivia", description="Play a game of 'Who said it?'")
async def trivia(interaction: discord.Interaction):
    await interaction.response.defer()

    try:
        # generate trivia from features.py
        game = await asyncio.wait_for(asyncio.to_thread(get_trivia), timeout=15.0)

        if "error" in game:
            await interaction.followup.send("❌ Not enough data to play trivia yet!")
            return
            
        options_text = "\n".join([f"• {opt}" for opt in game['options']])

        hint = game.get("hint")
        header = f"*{hint['date']} in {hint['channel']}*" if hint else f"*{game.get('category','General')} ({game.get('difficulty', 'medium')})*"
        response = f"🧠 **Who said this?**\n{header}\n\n"
        clean_quote = game['question'].replace('Who said: ', '').strip('"')

        response += f"**\"{clean_quote}\"**\n\n"
        response += f"**Options:**\n{options_text}\n\n"
        response += f"*(Spoiler alert)* ||**Answer:** {game['correct_answer']}||"

        await interaction.followup.send(response)
    except Exception as e:
        await interaction.followup.send(f"❌ Trivia broke: `{e}`")



# 10. /assess
@bot.tree.command(name="assess", description="Get a psychological evaluation of a server member")
async def assess(interaction: discord.Interaction, target: discord.Member = None):

    target = target or interaction.user
    await interaction.response.defer()

    base_names = [target.display_name, target.name, target.global_name, target.nick]
    aliases = set()

    for name in base_names:
        if name:
            aliases.add(name)
            aliases.add(name.lower())
            aliases.add(name.capitalize())

    alias_list = list(aliases)

    try:
        # call evaluation from assessment.py
        report = await generate_stats(alias_list, target.display_name, user_id=str(target.id))

        if "error" in report:
            await interaction.followup.send(f"❌ I don't have enough data on {target.mention} to judge them.")
            return


        stats = report["metrics"]
        
        response = f"🧠 **Psychological Profile: {report['subject']}**\n"
        response += f"📊 **Lines Analyzed:** {stats['total_lines_indexed']} | **Avg Length:** {stats['avg_line_length']} chars\n"
        response += f"🤬 **RAGE Rate:** {stats['caps_pct']}\n"
        response += f"🗣️ **Overused Words:** {', '.join(stats['top_words'])}\n\n"
        response += f"**Evaluation:**\n{report['evaluation']}"

        await interaction.followup.send(response)
        
    except Exception as e:
        import traceback
        traceback.print_exc()
        await interaction.followup.send("❌ Assessment broke.")


# nerdle
nerdle_group = app_commands.Group(name="nerdle", description="basically harder Wordle")

# 11./guess
@nerdle_group.command(name="guess", description="Use your 3 tries for the Wordle")
async def nerdle_guess(interaction: discord.Interaction, guess: str):
    await interaction.response.defer()

    # initialise word if game havent start
    if not game_state.word or game_state.solved:
        await interaction.followup.send("❌ No active game wei! Use `/nerdle start` to begin.")
        return

    response = game_state.evaluate_guess(guess, interaction.user)
    await interaction.followup.send(response)

# 12./status
@nerdle_group.command(name="status", description="Check current board and word length")
async def nerdle_status(interaction: discord.Interaction):
    if not game_state.word or game_state.solved:
        await interaction.response.send_message("❌ No active game la. Go start one la if want play play")
        return

    board = game_state.get_status_board()
    tries_used = game_state.player_tries.get(interaction.user.id, 0)

    await interaction.response.send_message(f"{board}\n\n*You have {3 - tries_used}/3 tries left, {interaction.user.display_name}.*")

bot.tree.add_command(nerdle_group)

# 13./start
@nerdle_group.command(name="start", description="Start a new Nerdle")
async def nerdle_start(interaction: discord.Interaction):
    await interaction.response.defer()

    if not game_state.word or game_state.solved:
        await game_state.generate_word()
        board = game_state.get_current_board()
        await interaction.followup.send(f"⚠️**NEW SENTENCE GENERATED!**\nGood luck bois.\n\n{board}")
    else:
        await interaction.followup.send("⚠️ **Game is already running woi!** Use `/nerdle status` to see the board.")

# 14./type
@bot.tree.command(name="type", description="Test your typing speed")
async def type_test(interaction: discord.Interaction):

    await interaction.response.defer()
    print(f"\n[debug] /type started by {interaction.user.display_name}")

    target_sentence = ""

    try:
        response = await asyncio.wait_for(
            genai_client.aio.models.generate_content(
                model = "gemini-3.5-flash-lite",
                contents=(
                    "Write a single sentence completely unique, tongue-twister-like and chaotic sentence (around 20-35 words) to be used as typing speed test."
                    "Output ONLY the raw sentence text. No quotation marks, no emojis, no markdown."
                ),
                config=types.GenerateContentConfig(
                    temperature= 0.9,
                    max_output_tokens= 80
                )

            ),
            timeout= 4.0
        )
        target_sentence = response.text.strip().strip('"').strip("'")
        print(f"[debug] /type generated")

    except Exception as e:
        # just in case scam altman stole all the server
        fallbacks = [
            "The quick brown fox jumped over the remarkably lazy developer who was sleeping.",
            "My mechanical keyboard is louder than my internal monologue and twice as annoying."
        ]
        target_sentence = random.choice(fallbacks)

    # just in case copy paste
    anti_cheat_text = "".join(char + "\u200b" for char in target_sentence)

    await interaction.followup.send(
        f"**Typing Test!** Type the following as fast as u can booooooi\n"
        f"Timer starts NOOOOOOOOOW!\n\n> {anti_cheat_text}"
    )

    start_time = time.time()

    def check(m):
        return m.author == interaction.user and m.channel == interaction.channel

    try:
        msg = await bot.wait_for('message', check=check, timeout= 60.0)
    except asyncio.TimeoutError:
        await interaction.channel.send(f"⏳ {interaction.user.mention}, Tik Tok slow poke game over")
        return

    end_time = time.time()
    time_taken = end_time - start_time
    user_input = msg.content.strip()

    word_count = len(target_sentence)/ 5
    minutes = time_taken / 60
    wpm = round(word_count / minutes)

    matcher = difflib.SequenceMatcher(None, target_sentence, user_input)
    accuracy = round(matcher.ratio() * 100, 2)

    verdict = "🔥 Cookin'!" if accuracy == 100 else "🤡 So many typo, u asian or not? GO back to school!" if accuracy > 85 else "💀 Folded under 0 pressure"
    if accuracy < 10:
        verdict = "🚨 CHEATER CHEATER PANTS ON FIRE"
        wpm = 0

    await msg.reply(
        f"⏱️ **Time:** {time_taken:.2f} seconds\n"
        f"⌨️ **Speed:** {wpm} WPM\n"
        f"🎯 **Accuracy:** {accuracy}%\n"
        f"*{verdict}*"
    )

# 15./impersonate
@bot.tree.command(name="impersonate", description="The Mimic?!?!")
async def impersonate_cmd(interaction: discord.Interaction, target: discord.Member, topic: str):

    await interaction.response.defer()
    await interaction.channel.typing()

    base_names = [target.display_name, target.name, target.global_name, target.nick]
    aliases = set()
    for name in base_names:
        if name:
            aliases.add(name)
            aliases.add(name.lower())
            aliases.add(name.capitalize())
        alias_list = list(aliases)

    response_text = await generate_impersonation(alias_list, target.display_name, topic, str(target.id))

    await interaction.followup.send(
        f"**{target.display_name}**'s thoughts on **{topic}**:\n\n> {response_text}"
    )

# 16. /tldr
@bot.tree.command(name="tldr", description="Summarizes the recent chaos in this channel")
async def tldr_cmd(interaction: discord.Interaction, limit: int = 50):

    await interaction.response.defer()

    # scrape recent msg
    messages = []

    async for msg in interaction.channel.history(limit=limit):
        if msg.content.strip() and not msg.author.bot:
            messages.append(f"{msg.author.display_name}: {msg.content}")

    if len(messages) < 5:
        await interaction.followup.send("❌ I think everone ded in here. They in nania?")
        return
    messages.reverse()
    chat_log = "\n".join(messages)

    prompt = (
        f"Read this revent chat log from a Discord channel:\n\n{chat_log}\n{get_all_cached_preferences_block()}\n\n"
        f"Write a sarcastic 2-5 sentence that summarize whatever was said."
        f"Mock their trivial arguments or erratic behaviour too if any."
        f"Output ONLY the summary text."
    )

    try:
        summary = await generate_with_fallback(
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT,
                temperature=0.6,
                max_output_tokens=250
            ),
            timeout=12.0
        )
        await interaction.followup.send(f"📜 **TL;DR ({limit} messages):**\n\n> {summary}")

    except asyncio.TimeoutError:
        await interaction.followup.send("❌ Gemini timed out while summarizing.")
    except Exception as e:
        await interaction.followup.send(f"❌ Ai error: {str(e)}")

# 17./receipt
@bot.tree.command(name="receipts", description = "UNO REVERSE!!!")
async def receipts_cmd(interaction: discord.Interaction, target: discord.Member, claim: str):

    await interaction.response.defer()
    await interaction.channel.typing()

    alias_list = [target.name, target.display_name]
    if target.nick:
        alias_list.append(target.nick)

    response_text = await generate_receipts(alias_list, target.display_name, claim, str(target.id))

    await interaction.followup.send(
        f"**The Claim:** *\"{claim}\"*\n"
        f"**Target:** {target.mention}\n\n"
        f"{response_text}"
    )


# 18./likes
@bot.tree.command(name="likes", description="See what you like.")
async def view_inferred_likes(interaction: discord.Interaction, target: discord.Member = None, refresh: bool = False):
    target = target or interaction.user
    await interaction.response.defer()
    aliases = list({n for n in [target.display_name, target.name, target.global_name, target.nick] if n})
    prefs = await get_member_preferences(str(target.id), aliases, target.display_name, force_refresh=refresh)

    if not prefs["likes"] and not prefs["dislikes"]:
        await interaction.followup.send(F"❌ Not enough messages from {target.display_name} to figure out what thye likes.")
        return

    likes_str = ", ".join(prefs["likes"]) or "*None detected*"
    dislikes_str = ", ".join(prefs["dislikes"]) or "*None detected*"
    await interaction.followup.send(
        f"🧠 **{target.display_name}'s Auto-Detected Profile**\n"
        f"❤️ **Likes:** {likes_str}\n"
        f"💀 **Dislikes:** {dislikes_str}"
    )


# 19./sum
@bot.tree.command(name="sum", description="Assess for dummies")
async def sum_member(interaction: discord.Interaction, target: discord.Member = None):
    target = target or interaction.user
    await interaction.response.defer()

    base_names = [target.display_name, target.name, target.global_name, target.nick]
    aliases = set()
    for name in base_names:
        if name:
            aliases.add(name)
            aliases.add(name.lower())
            aliases.add(name.capitalize())

    aliases_list = list(aliases)

    try:
        summary = await generate_three_word_summary(aliases_list, target.display_name, user_id=str(target.id))
        await interaction.followup.send(f"🧾 **{target.display_name}** in 3 words:\n> **{summary}**")
    except Exception as e:
        traceback.print_exc()
        await interaction.followup.send(f"❌ `/sum` broke, ig the artificial intelligence no more brain cells: `{e}`")


# 19./compare
@bot.tree.command(name="compare", description="Who is what?")
@app_commands.describe(
    user1 = "First member to be compared with",
    user2 = "Second member (leave empty for yourself)"
)
async def compare_members(
    interaction: discord.Interaction,
    user1: discord.Member,
    user2: discord.Member = None
):
    user2 = user2 or interaction.user

    if user1.id == user2.id:
        await interaction.response.send_message(
            f"Comparing {user1.mention} to themselves, truly self-cest of you."
        )
        return

    await interaction.response.defer()

    try:
        result = await generate_comparison(
            _build_aliases(user1), user1.display_name, str(user1.id),
            _build_aliases(user2), user2.display_name, str(user2.id)
        )

        if "error" in result:
            await interaction.followup.send(f"❌{result['error']}")
            return

        s1, s2 = result["stats1"], result["stats2"]
        shared = ", ".join(result["shared_likes"]) if result["shared_likes"] else "*Nothing in common*"

        response =(
            f"⚔️ **Head-to-Head: {result['name1']} vs {result['name2']}**\n\n"
            f"📊 **Lines indexed:** {s1['total_lines_indexed']} vs {s2['total_lines_indexed']}\n"
            f"📏 **Avg Length:** {s1['avg_line_length']} vs {s2['avg_line_length']} chars\n"
            f"🤬 **RAGE Rate:** {s1['caps_pct']} vs {s2['caps_pct']}\n"
            f"❤️ **Shared Likes:** {shared}\n\n"
            f"{result['analysis']}"
        )

        await interaction.followup.send(response)
    except Exception as e:
        traceback.print_exc()
        await interaction.followup.send(f"❌ `/compare` , try comapring yourself. `{e}`")

# start the bot
bot.run(TOKEN)